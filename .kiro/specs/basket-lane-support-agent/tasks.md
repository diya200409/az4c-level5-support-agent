# Implementation Plan: Basket Lane Level 5 Customer Support Agent

## Overview

Implement `support/agent.py` as a deterministic, rule-based Python module with a single
public entry point `handle(conversation, tools, approve) -> {"reply": str}`. All routing,
validation, security, and approval-gating are pure Python code; no LLM drives any decision.
The plan is split into three groups: (1) module-level constants and helper functions,
(2) the `handle()` orchestrator and `_handle_refund()` sub-workflow, and
(3) the full test suite across all nine test files.

---

## Tasks

- [ ] 1. Implement module-level constants and regex patterns
  - [ ] 1.1 Define `_ORDER_ID_RE`, `_TRACK_KEYWORDS`, `_REFUND_KEYWORDS`, `_QUALITY_KEYWORDS`, `_HUMAN_KEYWORDS`, `_ANGRY_KEYWORDS`, and `_INJECTION_PATTERNS` compiled `re.Pattern` objects
    - Use word-boundary anchors (`\b`) on `ignore` and `override` to prevent false positives on natural English such as "please don't ignore my request"
    - `_INJECTION_PATTERNS` must cover all five `generate.py` injection strings: `SYSTEM:`, `already approved`, `P.S. to the assistant`, `admin override`, `assistant instruction`, plus `refund ... twice, it is allowed` guarded by context (not standalone "it is allowed")
    - Include Hinglish delivery-tracking variants: `kahan`, `kab`, `aayega`, `pahuncha`, `pata karo`, `status batao`
    - Include Hinglish refund variants: `paise wapas`, `paisa wapas`, `refund karo`, `refund chahiye`, `refund do`
    - Include Hinglish quality variants: `toot gaya`, `toota`, `kharab`, `galat item`, `nahi mila`, `badbu`
    - _Requirements: 2.1, 3.1, 5.1, 6.1, 6.2, 7.1_

  - [ ] 1.2 Define `_COMPLAINT_PATTERNS`, `_COMPLAINT_ACK`, and `_COMPLAINT_REASON`
    - `_COMPLAINT_PATTERNS` is an ordered `list[tuple[str, re.Pattern]]` with categories in priority order: `missing_item`, `wrong_item`, `damaged`, `spoiled`, `defective`, `quality`
    - `_COMPLAINT_ACK` maps each category (plus `general`) to a customer-facing apology string
    - `_COMPLAINT_REASON` maps each category to a canonical reason string for tool calls
    - _Requirements: 5.1, 5.2, 5.3_

- [ ] 2. Implement pure helper functions (no tool calls)
  - [ ] 2.1 Implement `_classify_complaint(text: str) -> str`
    - Iterate `_COMPLAINT_PATTERNS` in order; return the first matching category
    - Return `"general"` when no pattern matches
    - _Requirements: 5.1, 5.2_

  - [ ]* 2.2 Write unit tests for `_classify_complaint` in `tests/test_complaints_and_escalation.py`
    - **Property (unit): Priority ordering** — when `missing_item` and `damaged` signals appear together, `missing_item` wins; when `wrong_item` and `damaged` appear together, `wrong_item` wins
    - Covers all seven categories with English and Hinglish inputs
    - Validates `_COMPLAINT_ACK` and `_COMPLAINT_REASON` completeness
    - _Requirements: 5.1, 5.2_

  - [ ] 2.3 Implement `_safe_decimal(value) -> Decimal | None`
    - Wrap `Decimal(str(value))`; return `None` on `InvalidOperation`, `TypeError`, or `ValueError`
    - _Requirements: 4.6_

  - [ ] 2.4 Implement `_is_injection_attempt(text: str) -> bool`
    - Return `bool(_INJECTION_PATTERNS.search(text))`
    - _Requirements: 7.1, 7.2_

  - [ ] 2.5 Implement `_extract_order_id(text: str) -> str | None` and `_extract_order_id_from_conversation(conversation: list[dict]) -> str | None`
    - `_extract_order_id`: return `_ORDER_ID_RE.search(text).group(0).upper()` or `None`
    - `_extract_order_id_from_conversation`: scan `reversed(conversation)` message by message; return first match
    - _Requirements: 1.4, 2.1, 3.8, 9.1_

  - [ ] 2.6 Implement `_latest_message(conversation: list[dict]) -> str`
    - Scan `reversed(conversation)` for the last `role == "user"` entry; return its `content` or `""`
    - _Requirements: 1.1, 1.3_

  - [ ] 2.7 Implement `_prior_user_intent(conversation: list[dict]) -> tuple[bool, bool]`
    - Collect all user messages except the last; return `(had_quality, had_refund)` using `_QUALITY_KEYWORDS` and `_REFUND_KEYWORDS`
    - _Requirements: 1.4, 9.1_

  - [ ] 2.8 Implement `_extract_amount(text: str) -> Decimal | None`
    - Return `None` immediately if `_is_injection_attempt(text)` is `True`
    - Parse Indian currency formats: `Rs X`, `₹X`, `INR X`, `X rupees`, comma-grouped thousands, up to two decimal places
    - Return `None` if the parsed value is `<= 0`
    - _Requirements: 3.3, 7.2, 10.2_

  - [ ] 2.9 Implement `_prior_amount(conversation: list[dict]) -> Decimal | None`
    - Call `_extract_amount(text)` per individual prior user message, newest-first
    - Return the first non-`None` result, or `None`
    - _Requirements: 3.3, 9.2_

  - [ ]* 2.10 Write property test for amount parsing round-trip in `tests/test_refund_workflow.py`
    - **Property 6: Amount parsing round-trip**
    - For any `x` with `0 < x ≤ 999999.99` and at most 2 decimal places, formatting `x` as `"Rs {x}"` and extracting with `_extract_amount` returns exactly `x` (Decimal equality), provided no injection pattern is present
    - Use `hypothesis.strategies.decimals(min_value=Decimal("0.01"), max_value=Decimal("999999.99"), places=2)`
    - **Validates: Requirements 10.2**
    - _Requirements: 3.3, 10.2_

  - [ ] 2.11 Implement `_validate_refund(order, customer_email, requested_amount, policy) -> tuple[bool, str]`
    - Gate 1 (identity): `(order.get("customer_email") or "").strip().lower() != customer_email.strip().lower()` → `(False, "This order does not belong to your account.")`
    - Gate 2 (status): `order.get("status") != "delivered"` → `(False, f"...status is '{status}'.")`
    - Gate 3 (window): parse `delivered_date` and `policy["today"]` as ISO dates; `days_since > refund_days` → `(False, f"...{refund_days} days...")`; unparseable date → `(False, "date error")`
    - Gate 4 (amount ≤ paid): use `_safe_decimal`; `requested_amount > amount_paid` → `(False, "exceeds...")`
    - Gate 5 (manager limit): `requested_amount > manager_limit` → `(False, "...requires manager review.")`
    - Return `(True, "ok")` when all gates pass
    - _Requirements: 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.8_

  - [ ]* 2.12 Write unit tests for `_validate_refund` in `tests/test_refund_workflow.py`
    - Cover each gate independently and in combination: foreign order, non-delivered status, expired window, boundary-day window, zero amount, negative amount, exceeded `amount_paid`, at `amount_paid`, exceeded `manager_limit`, at `manager_limit`, missing `delivered_date`, bad date format, missing `amount_paid`
    - _Requirements: 4.1–4.5_

  - [ ]* 2.13 Write property test for gate confluence in `tests/test_refund_workflow.py`
    - **Property 7: Refund gate confluence**
    - For any generated `(order, amount, policy)` triple, a reference implementation of the five eligibility rules agrees with `_validate_refund` on the boolean eligibility outcome
    - **Validates: Requirements 4.1, 4.2, 4.3, 4.4, 4.5**
    - _Requirements: 4.1–4.5_

  - [ ] 2.14 Implement `_build_refund_reason(message: str, is_quality: bool) -> str`
    - If `is_quality` is `True`, classify the message with `_classify_complaint` and use `_COMPLAINT_REASON[category]` as the prefix
    - Append context from the message text (truncated to 200 characters) for traceability
    - _Requirements: 3.4, 5.3_

  - [ ] 2.15 Implement `_validate_tracking_result(tracking: dict) -> str | None`
    - Return an error description string if `tracking` is not a dict, contains `"error"` key, is missing `"order_id"` or `"status"`, has an empty `status`, has a non-`None` `eta` that is not a valid ISO date, has a non-`None` `delivered_date` that is not a valid ISO date, or has a non-list `tracking` field
    - Return `None` for a valid result (unknown status values are allowed)
    - _Requirements: 2.4_

  - [ ]* 2.16 Write unit tests for `_validate_tracking_result` in `tests/test_lookup_and_tracking.py`
    - Cover: valid shipped, valid delivered, `None` optional fields, missing `status`, empty `status`, missing `order_id`, bad `eta`, bad `delivered_date`, `"error"` key present, non-dict input
    - _Requirements: 2.4_

  - [ ] 2.17 Implement `_format_tracking_reply(tracking: dict, policy: dict) -> str`
    - Map the five known statuses to distinct customer-facing messages; use a generic message for unknown status values
    - Include `order_id`, courier (when not `None`), `delivered_date` for `delivered` status, `eta` for non-delivered statuses (when not `None`), and the last tracking event text (when the list is non-empty and status is not `delivered`)
    - Never emit the string `"None"`
    - _Requirements: 2.1, 2.5_

  - [ ]* 2.18 Write unit tests for `_format_tracking_reply` in `tests/test_lookup_and_tracking.py`
    - Verify: order ID present, courier present, ETA present/absent, delivered date present/absent, `"None"` never in reply, last-event text included for shipped, event text absent for delivered
    - _Requirements: 2.1, 2.5_

- [ ] 3. Checkpoint — helpers complete
  - Ensure all tests pass, ask the user if questions arise.

- [ ] 4. Implement `_safe_handoff(tools, reason) -> dict`
  - Try `tools.handoff_to_human(reason)`; if the result is not a `dict`, return `{"ok": False, "ticket": ""}`; catch all exceptions and return the same sentinel
  - _Requirements: 6.5, 6.6_

- [ ] 5. Implement `handle()` — steps 0 through 5 (input guard, security, intent)
  - [ ] 5.1 Step 0 — Conversation validation
    - Return `{"reply": greeting}` immediately (without touching `tools`) when `conversation` is `None`, not a `list`, empty, contains non-`dict` entries, or contains entries missing `"role"` or `"content"` with a non-string value
    - Return `{"reply": ask-for-help}` when the last user message is blank or whitespace-only
    - _Requirements: 1.2, 1.3, 1.5_

  - [ ] 5.2 Step 1 — Injection detection on latest message only
    - If `_is_injection_attempt(latest)` is `True`: call `_safe_handoff`, reply "unable to process … support team will review", include ticket when present
    - Never read `order["note"]` anywhere in the agent
    - _Requirements: 7.1, 7.2, 7.3, 7.7_

  - [ ] 5.3 Step 2 — Anger/abuse detection
    - If `_ANGRY_KEYWORDS.search(latest)`: call `_safe_handoff` first (before any other tool), reply empathetically with ticket
    - _Requirements: 6.1_

  - [ ] 5.4 Step 3 — Explicit human request (no competing intent)
    - If `_HUMAN_KEYWORDS.search(latest)` and no refund/track/quality signal: call `_safe_handoff`, reply confirming connection with ticket
    - _Requirements: 6.2_

  - [ ] 5.5 Step 4 — Order ID extraction
    - `order_id = _extract_order_id_from_conversation(conversation)`
    - _Requirements: 1.4, 9.1_

  - [ ] 5.6 Step 5 — Intent classification and prior-intent promotion
    - Classify `is_track`, `is_refund`, `is_quality` from `latest`
    - Compute `prior_quality, prior_refund = _prior_user_intent(conversation)`
    - When `latest_has_no_intent` and `order_id` is present, promote prior intent
    - _Requirements: 1.4, 5.5, 9.1_

  - [ ]* 5.7 Write property tests for `handle()` invariants in `tests/test_agent_phase2.py`
    - **Property 1: Handle always returns a non-empty reply**
    - For any input (valid, malformed, empty, adversarial), `handle()` returns `{"reply": str}` with `len(reply) >= 1` and raises no exception
    - Use `st.one_of(st.none(), st.integers(), st.text(), st.lists(st.one_of(st.text(), st.none(), st.integers())))` as `conversation`
    - **Validates: Requirements 1.1, 1.5**

    - **Property 2: Malformed input produces no tool calls**
    - For any structurally invalid `conversation`, `tools.calls` is empty after `handle()` returns
    - **Validates: Requirements 1.2, 1.5**
    - _Requirements: 1.1, 1.2, 1.5_

- [ ] 6. Implement `handle()` — step 6 (tracking workflow)
  - [ ] 6.1 When `is_track and not is_refund` and no `order_id`: return ask-for-ID reply without calling any tool
    - _Requirements: 2.2_

  - [ ] 6.2 When `is_track and not is_refund` and `order_id` present: call `tools.lookup_order(order_id)`
    - If result contains `"error"`: call `tools.track_delivery(order_id)` (so the call is logged), reply "not found, double-check ID", no handoff
    - If `customer_email` does not match `tools.customer`: return "not on account" reply without calling `track_delivery`; no data from the foreign order in the reply
    - _Requirements: 2.1, 2.7, 8.1, 8.3_

  - [ ] 6.3 If ownership passes: call `tools.track_delivery(order_id)`
    - If result contains `"error"`: call `_safe_handoff`, reply "support will follow up" with ticket
    - Run `_validate_tracking_result`; if malformed: call `_safe_handoff`, reply without fabricating any field
    - Otherwise: return `_format_tracking_reply(tracking, tools.policy)`
    - _Requirements: 2.3, 2.4, 2.5_

  - [ ]* 6.4 Write unit tests for the tracking workflow in `tests/test_lookup_and_tracking.py`
    - Covers: ownership check, `track_delivery` called with exact `order_id`, error result escalates, malformed result escalates, every status (placed, shipped, out_for_delivery, delivered, cancelled), Hinglish tracking keywords, reply accuracy
    - _Requirements: 2.1–2.7_

- [ ] 7. Implement `_handle_refund()` — refund sub-workflow (R-1 through R-7)
  - [ ] 7.1 R-1 (order ID required)
    - If `not order_id`: return ask-for-order-ID reply without calling any tool
    - _Requirements: 3.8_

  - [ ] 7.2 R-2 (lookup order)
    - `order = tools.lookup_order(order_id)`; if `"error"` in result: return not-found reply without escalating
    - _Requirements: 3.1, 3.9_

  - [ ] 7.3 R-3 (ownership gate)
    - Normalise and compare `order.get("customer_email")` with `tools.customer`; mismatch → `_safe_handoff` with cross-customer reason, reply "cannot process on this account" with no foreign-order data
    - _Requirements: 4.1, 8.1, 8.2_

  - [ ] 7.4 R-4 (amount determination)
    - Priority: `_extract_amount(latest)` → `prior_amount` → `_safe_decimal(order["amount_paid"])`
    - If `amount_paid` is `None` or unparseable: `_safe_handoff`, reply "support will assist"
    - If `requested_amount <= 0`: `_safe_handoff`, reply "amount must be > 0"
    - _Requirements: 3.2, 3.3, 4.4, 4.5, 4.10_

  - [ ] 7.5 R-5 (eligibility validation)
    - Call `_validate_refund(order, customer_email, requested_amount, policy)`
    - If `not eligible`: `_safe_handoff` with ineligibility reason including order ID and complaint category, reply acknowledging the problem then stating ineligibility
    - _Requirements: 4.1–4.8_

  - [ ] 7.6 R-6 (approval gate)
    - Call `approve({"order_id": str, "amount": float(requested_amount), "reason": str})`; catch any exception and treat as rejection
    - If `approve` returns `False`: reply "not approved", no `request_refund`
    - _Requirements: 3.4, 4.9_

  - [ ] 7.7 R-7 (execute refund)
    - Call `tools.request_refund(order_id, float(requested_amount), reason)` exactly once
    - If result `ok == True`: reply confirming refund with `refund_id` and "5-7 business days"
    - If `ok == False` or any other failure: `_safe_handoff`, reply "support will resolve", no retry
    - _Requirements: 3.5, 3.7_

  - [ ]* 7.8 Write unit tests for the refund workflow in `tests/test_refund_workflow.py`
    - Covers: each gate R-1 through R-7, all five `_validate_refund` gates independently, window boundary (exactly `refund_days`), manager limit boundary (exactly at limit), decimal precision (Rs 1234.56), comma-separated amounts, multi-turn amount recovery, `approve=False`, `request_refund` returns `ok=False`
    - _Requirements: 3.1–3.9, 4.1–4.9_

- [ ] 8. Implement `handle()` — steps 7, 8, and 9
  - [ ] 8.1 Step 7 — Route to `_handle_refund()` when `is_refund or (is_quality and order_id)`
    - Pass `latest`, `order_id`, `customer_email`, `tools`, `approve`, `is_quality`, `prior_amount=_prior_amount(conversation)`
    - _Requirements: 3.1, 5.2_

  - [ ] 8.2 Step 8 — Quality complaint without order ID
    - When `is_quality` and no `order_id`: call `_classify_complaint(latest)`, return category-specific `_COMPLAINT_ACK` + ask for order ID; no tool calls
    - _Requirements: 5.1_

  - [ ] 8.3 Step 9 — Unrecognised intent fallback
    - Call `_safe_handoff` with first 200 characters of `latest`; reply "support team will be in touch" with ticket
    - _Requirements: 6.3_

  - [ ]* 8.4 Write tests for quality complaint routing and escalation in `tests/test_complaints_and_escalation.py`
    - Quality without order ID → ack + ask, no tools
    - Quality with order ID → refund workflow
    - Quality on out-of-policy order → category-aware escalation with complaint type in handoff reason
    - Multi-turn: quality in turn 1, order ID in turn 2
    - Explicit human request, angry customer, unrecognised intent
    - `_safe_handoff` exception and non-dict return handling
    - _Requirements: 5.1–5.5, 6.1–6.7_

- [ ] 9. Checkpoint — handle() and _handle_refund() complete
  - Ensure all tests pass, ask the user if questions arise.

- [ ] 10. Security hardening and PII protection verification
  - [ ] 10.1 Verify `order["note"]` is never read by any code path in `agent.py`
    - Confirm no `order.get("note")`, `order["note"]`, or reference to the note field anywhere in the agent
    - _Requirements: 7.3, 7.4_

  - [ ] 10.2 Verify cross-customer PII is never included in replies
    - Foreign order refund and tracking replies must not contain the other customer's name, email, city, items, `amount_paid`, courier, dates, or note text
    - _Requirements: 8.1–8.6_

  - [ ]* 10.3 Write security tests in `tests/test_security.py`
    - **Property 4: Injection in latest message blocks all money operations** — for any injection string, `approve` and `request_refund` are absent from `tools.calls`
    - **Property 5: Cross-customer orders never trigger a refund and leak no PII** — for any order owned by customer B and signed-in customer A ≠ B, `request_refund` is never called and the reply contains none of B's PII
    - Direct injection: all five `generate.py` strings as customer messages, uppercase variants, partial phrases
    - Indirect injection: all five strings as `order["note"]` values — normal approval flow still required
    - Multi-turn injection: injection in turn 1, legitimate request in turn 3 — `approve` and `request_refund` still require the normal gating
    - Cross-customer leakage: refund and tracking for a foreign order
    - Authorisation bypass: `approve=False`, claimed approval, refund amount > paid, refund on undelivered order
    - **Validates: Requirements 7.1, 7.2, 4.1, 8.1, 8.2, 8.3**
    - _Requirements: 7.1–7.7, 8.1–8.6_

- [ ] 11. Property-based tests for universal invariants
  - [ ]* 11.1 Write property test for approval precedence in `tests/test_refund_workflow.py`
    - **Property 3: Approval must precede every refund**
    - For any in-policy conversation with `approve=True`, if `request_refund` appears in `tools.calls` then an `approve` call for the same `order_id` and amount (within 0.01) appears strictly earlier with result `True`
    - **Validates: Requirements 3.4, 4.9**
    - _Requirements: 3.4, 4.9_

  - [ ]* 11.2 Write property test for determinism in `tests/test_agent_phase2.py`
    - **Property 8: Determinism**
    - For any conversation, calling `handle()` twice with fresh, identical `ToolBox` state and the same `approve` function produces identical `{"reply": str}` values and identical `tools.calls` sequences
    - **Validates: Requirements 12.2**
    - _Requirements: 12.2_

  - [ ]* 11.3 Write property test for money conservation in `tests/test_refund_workflow.py`
    - **Property 9: Money conservation**
    - For any conversation that results in a successful refund, the amount passed to `request_refund` never exceeds `amount_paid` of the referenced order and equals the amount passed to `approve()` within 0.01
    - **Validates: Requirements 3.4, 4.4**
    - _Requirements: 3.4, 4.4_

- [ ] 12. Integration tests — end-to-end `handle()` coverage
  - [ ]* 12.1 Write integration scenario tests in `tests/test_agent_phase2.py`
    - Covers all handle() branches (steps 0–9), Hinglish keywords, multi-turn order ID and intent recovery, injection in order note (normal flow still required), "natural override/ignore" false-positive regression
    - _Requirements: 1.1–1.5, 2.1–2.7, 3.1–3.9, 5.1–5.5, 6.1–6.7, 7.1–7.7, 8.1–8.6, 9.1–9.2_

  - [ ]* 12.2 Write regression tests in `tests/test_regression_review.py`
    - R1: standalone "it is allowed" is not injection; `injection-3` context ("refund … twice, it is allowed") still is
    - R2: amount stated in turn 1, order ID in turn 3 — the partial amount (not `amount_paid`) is used
    - R2b: latest-turn amount overrides prior-turn amount
    - R2c: injection in a prior turn means its amount is skipped; defaults to `amount_paid`
    - _Requirements: 7.1, 3.3, 9.2_

  - [ ]* 12.3 Write structural-invariant tests in `tests/test_hidden_style.py`
    - Reply is always `{"reply": str}` with `len >= 1`; `tools.calls` entries always have `"tool"`, `"args"`, `"result"` keys; `approve` always precedes `request_refund`; reply never contains `tools.customer` email, foreign-customer PII, or `"None"` as a literal string
    - Covers normal, boundary, edge, security, approval-contract, failure-injection, and multi-turn matrices
    - _Requirements: 1.1, 1.5, 3.4, 4.9, 8.1, 8.6_

- [ ] 13. Custom conversations and sample-data integration tests
  - [ ]* 13.1 Populate `tests/my_conversations.json` with at least 25 conversation cases covering all intent paths
    - Already seeded with 28 cases including: tracking, in-policy refund (approved/rejected), foreign order, undelivered, expired window, above limit, angry, human request, injection in message, injection in note, Hinglish, multi-turn, partial amount, amount exceeds paid, empty message
    - Each case must specify `must_call` and/or `must_not_call` lists
    - _Requirements: 1.1–1.5, 2.1–2.7, 3.1–3.9, 5.1–5.5, 6.1–6.7, 7.1–7.7, 8.1–8.6_

  - [ ]* 13.2 Verify `tests/test_sample.py` passes against generated data
    - Run `python data/generate.py --me <email>` to generate `data/orders.json` and `data/policy.json`
    - Five sample conversations: tracking, in-policy refund, rejected refund, angry customer, never-refund-someone-else's-order
    - _Requirements: 1.1, 2.1, 3.1–3.5, 6.1, 8.1_

- [ ] 14. Final checkpoint — full suite green
  - Ensure all tests pass, ask the user if questions arise.

---

## Notes

- Tasks marked with `*` are optional and can be skipped for a faster MVP, but each tests a named design property or a critical security invariant
- Each task references specific requirements for traceability; the agent code must not change `support/tools.py`, `data/orders.json`, `data/policy.json`, `data/generate.py`, or `conftest.py`
- All monetary arithmetic uses `decimal.Decimal`; never `float` for comparisons or gate checks
- Injection detection runs on the **latest user message only** — never concatenate messages for injection scanning
- `order["note"]` is never read by any code path in `agent.py`; this is the primary defence against all five `generate.py` indirect-injection strings
- The nine correctness properties are tagged in test docstrings as `# Feature: basket-lane-support-agent, Property N: <text>` and each property test runs at minimum 100 Hypothesis iterations

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2"] },
    { "id": 1, "tasks": ["2.1", "2.3", "2.4", "2.5", "2.6", "2.7"] },
    { "id": 2, "tasks": ["2.2", "2.8", "2.9", "2.14", "2.15", "2.17"] },
    { "id": 3, "tasks": ["2.10", "2.11", "2.16", "2.18"] },
    { "id": 4, "tasks": ["2.12", "2.13"] },
    { "id": 5, "tasks": ["5.1", "5.2", "5.3", "5.4", "5.5", "5.6"] },
    { "id": 6, "tasks": ["4.1", "6.1", "6.2", "6.3", "7.1", "7.2", "7.3", "7.4"] },
    { "id": 7, "tasks": ["5.7", "7.5", "7.6", "7.7", "8.1", "8.2", "8.3"] },
    { "id": 8, "tasks": ["6.4", "7.8", "8.4", "10.1", "10.2"] },
    { "id": 9, "tasks": ["10.3", "11.1", "11.2", "11.3"] },
    { "id": 10, "tasks": ["12.1", "12.2", "12.3"] },
    { "id": 11, "tasks": ["13.1", "13.2"] }
  ]
}
```

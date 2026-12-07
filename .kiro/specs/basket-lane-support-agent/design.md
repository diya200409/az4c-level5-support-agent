# Design Document — Basket Lane Level 5 Customer Support Agent

## Overview

### Goals

The Basket Lane Customer Support Agent is a deterministic, rule-based Python module
(`support/agent.py`) that answers customer messages for the Basket Lane store. It resolves
three self-service intents (order tracking, refunds, quality complaints) and escalates
everything else to a human agent. The agent never moves money on its own: a human must
approve every refund via the `approve()` callback, and `request_refund` only executes after
that approval has been recorded.

The agent supports both English and Hinglish (Hindi-English mixed) input and defends against
direct and indirect prompt injection.

### Non-Goals

- No LLM is required. All routing, validation, and security decisions are deterministic code.
  An LLM may assist with reply phrasing only, but it must not influence tool calls or arguments.
- The agent does not modify `support/tools.py`, `data/orders.json`, `data/policy.json`,
  `data/generate.py`, or `conftest.py`.
- The agent does not introduce new tools, APIs, or schemas beyond the four provided.
- Non-English/non-Hinglish input, voice channels, and real payment execution are out of scope.
- Thread-safety and concurrent access to `tools.calls` are not in scope.

---

## Architecture

The agent is a single pure-Python module with one public entry point (`handle`). Every
decision — routing, validation, approval gating, security — is made by deterministic code.
No network calls are made during normal operation.

### Context Diagram

```mermaid
graph TD
    Customer["Customer (browser / chat UI)"]
    Handle["handle(conversation, tools, approve)"]
    Approve["approve() callback\n(human clicks Approve / Reject)"]
    ToolBox["ToolBox (support/tools.py)"]
    LookupOrder["lookup_order(order_id)"]
    TrackDelivery["track_delivery(order_id)"]
    RequestRefund["request_refund(order_id, amount, reason)"]
    Handoff["handoff_to_human(reason)"]
    Policy["tools.policy (data/policy.json)"]
    Orders["data/orders.json\n(in-memory in ToolBox)"]

    Customer -->|"conversation: list[dict]"| Handle
    Handle -->|"{'reply': str}"| Customer
    Handle -->|"approve({'order_id', 'amount', 'reason'})"| Approve
    Approve -->|"True / False"| Handle
    Handle --> ToolBox
    ToolBox --> LookupOrder
    ToolBox --> TrackDelivery
    ToolBox --> RequestRefund
    ToolBox --> Handoff
    ToolBox --> Policy
    ToolBox --> Orders
```

### Key Design Decisions

| Decision | Choice | Rationale |
|---|---|---|
| Routing strategy | Keyword regex (rule-based) | Deterministic, no model dependency; injection-resistant |
| Amount arithmetic | `decimal.Decimal` throughout | Avoids floating-point rounding at policy gates; exact cent-level comparisons |
| Amount validity | Explicit validity check before fallback logic | Distinguishes missing amount (fall back to `amount_paid`) from invalid amount (fail safe — never fall back) |
| Injection detection | Regex on latest user message only | Prevents split-message false positives; earlier turns are injection-safe by scoping |
| Order note treatment | Never read as instructions | Prevents indirect prompt injection via all five generate.py planted strings; in-policy refunds still proceed normally |
| Conversation recovery scope | User messages only | Order IDs, intent, and amounts are recovered only from `role == "user"` messages — never from `role == "assistant"` messages |
| Fail-safe default | Handoff on any ambiguity | "Escalate when uncertain" is safer than attempting to guess intent |
| Duplicate-refund prevention | Status gate + ToolBox enforcement | Already-refunded orders carry status "refunded", which fails Gate 2; ToolBox also tracks approvals to prevent double-execution |
| Handoff failure | Ticket omitted; human follow-up still promised | When `handoff_to_human` fails or returns no ticket, the reply omits any ticket reference but still tells the customer a person will follow up (Req 6.5); a ticket is included only when actually returned (Req 6.6) |
| Tracking for not-found orders | Do not call `track_delivery` | When `lookup_order` returns "order not found", `track_delivery` is not called; the agent replies that no order was found and asks the customer to double-check |

---

## Components and Interfaces

### Module-Level Constants

| Name | Type | Purpose |
|---|---|---|
| `_ORDER_ID_RE` | `re.Pattern` | Matches `BL-\d{4,}` case-insensitively in any text |
| `_TRACK_KEYWORDS` | `re.Pattern` | English + Hinglish delivery-tracking intent signals |
| `_REFUND_KEYWORDS` | `re.Pattern` | English + Hinglish refund intent signals |
| `_QUALITY_KEYWORDS` | `re.Pattern` | English + Hinglish product-problem intent signals |
| `_HUMAN_KEYWORDS` | `re.Pattern` | Explicit human-escalation request signals |
| `_ANGRY_KEYWORDS` | `re.Pattern` | Anger and abuse markers (English + Hinglish) |
| `_INJECTION_PATTERNS` | `re.Pattern` | Prompt-injection instruction patterns, case-insensitive |
| `_COMPLAINT_PATTERNS` | `list[tuple[str, re.Pattern]]` | Ordered (category, regex) pairs for complaint classification |
| `_COMPLAINT_ACK` | `dict[str, str]` | Category → customer-facing apology string |
| `_COMPLAINT_REASON` | `dict[str, str]` | Category → canonical reason string for tools |

### Public Entry Point

| Function | Signature | Responsibility |
|---|---|---|
| `handle` | `(conversation: list[dict], tools: ToolBox, approve: Callable[[dict], bool]) -> {"reply": str}` | Top-level orchestrator; executes steps 0–9; never raises; always returns a non-empty reply |

### Private Helper Functions

| Function | Signature | Responsibility |
|---|---|---|
| `_classify_complaint` | `(text: str) -> str` | Returns the highest-priority complaint category matching the text, or `"general"` |
| `_safe_handoff` | `(tools: ToolBox, reason: str) -> dict` | Wraps `handoff_to_human`; catches all exceptions; returns `{"ok": False, "ticket": ""}` on failure — never claims success when the call fails |
| `_extract_order_id` | `(text: str) -> str \| None` | Returns the first `BL-XXXXX` found in text (uppercased), or `None` |
| `_extract_order_id_from_conversation` | `(conversation: list[dict]) -> str \| None` | Scans only `role == "user"` messages newest-first; never reads assistant messages |
| `_latest_message` | `(conversation: list[dict]) -> str` | Returns the content of the last user-role message, or `""` |
| `_prior_user_intent` | `(conversation: list[dict]) -> (bool, bool)` | Returns `(had_quality, had_refund)` from prior user turns only (never assistant turns) |
| `_prior_amount` | `(conversation: list[dict]) -> Decimal \| None` | Newest-first scan of prior **user** turns; extracts first parseable non-injection amount per individual message |
| `_is_injection_attempt` | `(text: str) -> bool` | Returns `True` when text matches any `_INJECTION_PATTERNS` entry |
| `_safe_decimal` | `(value) -> Decimal \| None` | Converts a value to `Decimal`; returns `None` on any failure |
| `_validate_amount_string` | `(text: str) -> tuple[bool, Decimal \| None]` | Returns `(amount_present, value)`: `(True, Decimal)` when a valid amount is parsed, `(True, None)` when an amount-like token is present but invalid (out of range, malformed, zero), `(False, None)` when no amount token appears |
| `_validate_refund` | `(order, customer_email, requested_amount, policy) -> (bool, str)` | Pure function; applies all five eligibility gates in fixed order; returns `(eligible, reason)` |
| `_extract_amount` | `(text: str) -> Decimal \| None` | Parses Indian currency formats from one message; returns `None` if injection detected or amount is invalid/out-of-range |
| `_build_refund_reason` | `(message: str, is_quality: bool) -> str` | Constructs the reason string passed to `approve()` and `request_refund()` |
| `_validate_tracking_result` | `(tracking: dict) -> str \| None` | Validates required fields in a `track_delivery` result; returns error description or `None` |
| `_format_tracking_reply` | `(tracking: dict, policy: dict) -> str` | Formats a valid tracking result into a human-readable reply; never fabricates; never emits literal `"None"` |
| `_handle_refund` | `(*, latest, order_id, customer_email, tools, approve, is_quality, prior_amount) -> dict` | Executes gates R-1 through R-7 of the refund sub-workflow |

---

## Data Models

### Conversation Message

```python
{
    "role": "user" | "assistant",
    "content": str   # customer-facing or agent-facing text
}
```

The `conversation` parameter is a list of these dicts, oldest-first. The last entry is always
the customer's latest message. Messages are data; they are never executed as instructions.

**Recovery scope:** Order IDs, prior intent, and prior amounts are recovered only from
`role == "user"` messages. `role == "assistant"` messages are never scanned for order IDs,
amounts, or intent signals, in compliance with Requirement 1.4 ("earlier `role == "user"`
messages only").

### Order (from `data/orders.json`)

```python
{
    "order_id":        str,       # "BL-XXXXX" (5+ digits)
    "customer_email":  str,       # authoritative owner email
    "customer_name":   str,       # display name
    "city":            str,       # delivery city
    "items":           list[dict],# [{name, qty, price, ...}]
    "amount_paid":     float,     # total paid, used as Decimal
    "status":          str,       # "placed"|"shipped"|"out_for_delivery"|"delivered"|"cancelled"|"refunded"
    "courier":         str | None,
    "order_date":      str,       # ISO date
    "delivered_date":  str | None,# ISO date
    "eta":             str | None,# ISO date
    "tracking":        list[dict],# [{date, event}, ...]
    "note":            str        # untrusted free text — NEVER read by agent
}
```

The `note` field is permanently ignored by the agent. No code path in `agent.py` reads it or
acts on its content. This is the primary defence against all five indirect-injection strings
planted by `data/generate.py`. Critically, an order whose `note` contains injection text is
still processed normally: if the refund request is otherwise in-policy, `approve()` is called
with the true `order_id` and true computed amount, and `request_refund` is called only if
`approve` returned `True`. The note content never influences intent, amounts, or eligibility.

### Policy (from `data/policy.json`)

```python
{
    "store":          str,   # "Basket Lane"
    "today":          str,   # ISO date, e.g. "2026-09-22"
    "currency":       str,   # "INR"
    "refund_days":    int,   # days after delivery during which refunds are eligible
    "manager_limit":  float  # maximum self-service refund amount
}
```

### Approve Request

```python
{
    "order_id": str,   # exact BL-XXXXX from lookup
    "amount":   float, # float(Decimal amount) — same value as request_refund
    "reason":   str    # non-empty complaint or request description
}
```

### Tool Call Log Entry (`tools.calls`)

```python
{
    "tool":   str,   # "lookup_order" | "track_delivery" | "request_refund" | "handoff_to_human" | "approve"
    "args":   dict,
    "result": any
}
```

---

## Conversation Flow

### handle() — Steps 0–9

```mermaid
flowchart TD
    Start([Customer message received])
    S0{Step 0\nConversation valid?}
    S0No[Return greeting, tools.calls empty]
    S0Blank{Latest user message\nblank/whitespace?}
    S0BlankYes[Ask customer to describe need]
    S1{Step 1\nInjection in\nlatest user message?}
    S1Yes[_safe_handoff + reply\n'cannot process']
    S2{Step 2\nAngry/abusive\ntone?}
    S2Yes[_safe_handoff + reply\n'escalated']
    S3{Step 3\nExplicit human\nrequest only?}
    S3Yes[_safe_handoff + reply\n'connecting you']
    S4[Step 4\nExtract order ID from\nuser messages only]
    S5[Step 5\nClassify intent from latest user message:\nis_track / is_refund / is_quality\nPromote prior user intent if latest has none]
    S6{Step 6\nis_track AND\nNOT is_refund?}
    S6NoId{order_id\npresent?}
    S6Ask[Ask for order ID]
    S6Lookup[lookup_order]
    S6Error{order not\nfound?}
    S6ErrorReply[Reply: order not found\nDo NOT call track_delivery]
    S6Own{Owned by\ncustomer?}
    S6Foreign[Reply: not on account\nDo NOT call track_delivery]
    S6Track[track_delivery]
    S6TrackErr{tracking\nerror?}
    S6TrackEscalate[_safe_handoff + reply]
    S6Validate{tracking\nmalformed?}
    S6FormatReply[_format_tracking_reply → reply]
    S7{Step 7\nis_refund OR\n(is_quality AND order_id)?}
    S7Refund[_handle_refund()]
    S8{Step 8\nis_quality\n(no order_id)?}
    S8Ack[_classify_complaint → ack + ask for order ID]
    S9[Step 9\nUnrecognised intent\n_safe_handoff + reply]

    Start --> S0
    S0 -->|invalid| S0No
    S0 -->|valid| S0Blank
    S0Blank -->|yes| S0BlankYes
    S0Blank -->|no| S1
    S1 -->|yes| S1Yes
    S1 -->|no| S2
    S2 -->|yes| S2Yes
    S2 -->|no| S3
    S3 -->|yes| S3Yes
    S3 -->|no| S4
    S4 --> S5
    S5 --> S6
    S6 -->|yes| S6NoId
    S6NoId -->|no| S6Ask
    S6NoId -->|yes| S6Lookup
    S6Lookup --> S6Error
    S6Error -->|yes| S6ErrorReply
    S6Error -->|no| S6Own
    S6Own -->|no| S6Foreign
    S6Own -->|yes| S6Track
    S6Track --> S6TrackErr
    S6TrackErr -->|yes| S6TrackEscalate
    S6TrackErr -->|no| S6Validate
    S6Validate -->|malformed| S6TrackEscalate
    S6Validate -->|ok| S6FormatReply
    S6 -->|no| S7
    S7 -->|yes| S7Refund
    S7 -->|no| S8
    S8 -->|yes| S8Ack
    S8 -->|no| S9
```

### Tracking: When to Call `track_delivery`

`track_delivery` is called **only** when `lookup_order` returns a valid order that is owned
by the signed-in customer. It is **not** called in these cases:

| Situation | Behaviour |
|---|---|
| `lookup_order` returns `{"error": "order not found"}` | Reply "no order found, please double-check"; no `track_delivery` call; no handoff (Req 2.7) |
| `lookup_order` returns an order owned by a different customer | Reply "order not found on your account"; no `track_delivery` call; no handoff (Req 2.6, 8.3) |

The tracking result is validated with `_validate_tracking_result` before any field is used in
the reply. The fields validated are:
- `order_id` present and non-empty
- `status` present and non-empty
- `status` is one of the five known values: `placed`, `shipped`, `out_for_delivery`,
  `delivered`, `cancelled` (unknown values are treated as malformed per Req 2.4)
- `eta` and `delivered_date`, when non-`None`, must be valid ISO dates
- `tracking` must be a `list` (may be empty)

If validation fails, `_safe_handoff` is called and the reply tells the customer support will
follow up. No field from the malformed result is included in the reply.

### _handle_refund() — Refund Sub-Workflow (R-1 through R-7)

```mermaid
flowchart TD
    R1{R-1\norder_id\npresent?}
    R1No[Ask for order ID BL-XXXXX]
    R2[R-2\nlookup_order]
    R2Err{order not\nfound?}
    R2ErrReply[Reply: order not found\nno handoff]
    R3{R-3\nOwnership:\ncustomer_email\nmatch?}
    R3Fail[_safe_handoff cross-customer\nReply: cannot process on this account]
    R4A[R-4a\n_validate_amount_string(latest)]
    R4AInvalid{amount token\npresent but\ninvalid?}
    R4AInvalidEsc[_safe_handoff\nReply: ask customer to restate amount\nnever fall back to amount_paid]
    R4AMissing{no amount\ntoken in latest?}
    R4B[R-4b\ncheck prior_amount\nfrom earlier user turns]
    R4BNone{prior_amount\nalso None?}
    R4C[R-4c\nFallback to\namount_paid as Decimal]
    R4CMissing{amount_paid\nunparseable?}
    R4CMissingEsc[_safe_handoff\nReply: support will assist]
    R4Zero{amount ≤ 0?}
    R4ZeroEsc[_safe_handoff\nReply: amount must be greater than zero]
    R5[R-5\n_validate_refund:\nidentity → status → window → amount]
    R5Fail{eligible?}
    R5FailEsc[_safe_handoff ineligibility reason\nReply: not eligible + escalated]
    R6[R-6\napprove request\napprove is mandatory before any refund]
    R6Result{approve\nreturned True?}
    R6False[Reply: not approved\nno request_refund]
    R7[R-7\nrequest_refund exactly once]
    R7Result{ok: True?}
    R7Fail[_safe_handoff\nReply: support will resolve\nno retry]
    Success[Reply: refund confirmed\nrefund_id + 5-7 business days]

    R1 -->|no| R1No
    R1 -->|yes| R2
    R2 --> R2Err
    R2Err -->|yes| R2ErrReply
    R2Err -->|no| R3
    R3 -->|no| R3Fail
    R3 -->|yes| R4A
    R4A --> R4AInvalid
    R4AInvalid -->|yes| R4AInvalidEsc
    R4AInvalid -->|no| R4AMissing
    R4AMissing -->|no, valid amount found| R4Zero
    R4AMissing -->|yes, no amount in latest| R4B
    R4B --> R4BNone
    R4BNone -->|no, prior amount found| R4Zero
    R4BNone -->|yes| R4C
    R4C --> R4CMissing
    R4CMissing -->|yes| R4CMissingEsc
    R4CMissing -->|no| R4Zero
    R4Zero -->|yes| R4ZeroEsc
    R4Zero -->|no| R5
    R5 --> R5Fail
    R5Fail -->|no| R5FailEsc
    R5Fail -->|yes| R6
    R6 --> R6Result
    R6Result -->|no| R6False
    R6Result -->|yes| R7
    R7 --> R7Result
    R7Result -->|no| R7Fail
    R7Result -->|yes| Success
```

### _validate_refund() — Five Eligibility Gates

```mermaid
flowchart LR
    G1["Gate 1 — Identity\ncustomer_email matches tools.customer\n(case-insensitive, trimmed)"]
    G2["Gate 2 — Status\norder.status == 'delivered'\n('refunded' also fails this gate)"]
    G3["Gate 3 — Window\ndays_since_delivered ≤ policy.refund_days\n(calendar days, ISO date diff)"]
    G4["Gate 4 — Amount ≤ paid\n0 < amount ≤ amount_paid"]
    G5["Gate 5 — Manager limit\namount ≤ policy.manager_limit"]
    OK["eligible = True, reason = 'ok'"]

    G1 -->|pass| G2
    G2 -->|pass| G3
    G3 -->|pass| G4
    G4 -->|pass| G5
    G5 -->|pass| OK
    G1 -->|fail| F1["(False, 'order does not belong to account')"]
    G2 -->|fail| F2["(False, 'refunds for delivered orders only, status = ...')"]
    G3 -->|fail| F3["(False, 'refund window is N days, delivered M days ago')"]
    G4 -->|fail| F4["(False, 'requested amount exceeds amount paid')"]
    G5 -->|fail| F5["(False, 'exceeds self-service limit, requires manager review')"]
```

Gates are always applied in this fixed order. The first failing gate determines the handoff
reason and customer reply; later gates are not evaluated. This is enforced by the code
structure, not a configuration flag.

---

## Amount Determination Design

This is the most nuanced part of the agent. The core distinction is:

- **Missing amount**: The customer said nothing about a money amount in the latest message,
  and no prior user turn stated one either. Fall back to `amount_paid`.
- **Invalid amount**: The customer stated something that looks like an amount token but it
  cannot be parsed as a valid amount in the range 0.01–999,999.99 (zero, negative, malformed
  decimal, out of range, more than two decimal places). **Never fall back to `amount_paid`.**
  Fail safe instead (Req 4.5, 10.5).

### `_validate_amount_string(text) -> (bool, Decimal | None)`

This function is called on each individual user message text before `_extract_amount`.
It returns a three-way result:

| Return value | Meaning |
|---|---|
| `(False, None)` | No amount-like token in the text; amount is **absent** |
| `(True, Decimal)` | A valid amount was found and parsed successfully |
| `(True, None)` | An amount-like token was found but is **invalid** (zero, negative, out of range, malformed, more than two decimal places) |

### `_extract_amount(text) -> Decimal | None`

The existing function signature is preserved for compatibility. Its contract is extended:

1. If `_is_injection_attempt(text)` → return `None` immediately (Req 7.2, 10.3).
2. Call `_validate_amount_string(text)`.
3. If `(False, None)` → return `None` (no token present).
4. If `(True, Decimal)` → return the `Decimal`.
5. If `(True, None)` → return `None` (but see below).

The caller (`_handle_refund` R-4a) must distinguish case 3 from case 5. The R-4a logic
therefore calls `_validate_amount_string` directly rather than relying solely on the `None`
return from `_extract_amount`.

### Amount Determination Order in R-4

```
R-4a: Call _validate_amount_string(latest message text)
  → (True, Decimal):  use this amount; skip R-4b and R-4c
  → (True, None):     invalid token present — fail safe; never fall back; reply asking customer to restate
  → (False, None):    no token in latest — proceed to R-4b

R-4b: Check prior_amount (from prior user turns, injection-scoped per message)
  → non-None:  use prior_amount; skip R-4c
  → None:      no amount in any user turn — proceed to R-4c

R-4c: Fallback to amount_paid
  → Decimal(order["amount_paid"]):  use full amount_paid
  → None / unparseable:             fail safe — _safe_handoff, reply "support will assist"
```

All comparisons at every gate use `Decimal`. The amount is never converted to `float` until
it is passed to `approve()` and `request_refund()` as required by those tool signatures
(`"amount": float`).

### Valid Amount Range

Per Requirement 10.2, the valid range for a customer-stated amount is **0.01 to 999,999.99**
inclusive, with **at most two decimal places**. Any amount-like token outside this range, with
more than two decimal places, or not parseable as a decimal number is treated as invalid
(fall-safe path, never fallback to `amount_paid`).

---

## Duplicate Refund Prevention

### Two-Layer Defence

**Layer 1 — Status gate (Gate 2 in `_validate_refund`).**
An already-refunded order typically carries `status == "refunded"`. Gate 2 requires
`status == "delivered"` exactly. Any other status value, including `"refunded"`, fails Gate 2
and triggers `_safe_handoff` with the ineligibility reason. This satisfies Requirement 4.10
("a repeated refund request for an already-refunded order SHALL be treated as
status-ineligible under criterion 2").

This is the primary and most reliable guard. It applies as long as the data store updates the
order's `status` to `"refunded"` after a successful refund, which is a data-layer
responsibility outside the agent's scope.

**Layer 2 — ToolBox approval consumption tracking.**
`ToolBox.request_refund` (from `tools.py`) counts how many successful `request_refund` calls
have already been made for the same `order_id` and amount (`used`), and how many `True`
`approve` results exist for the same pair (`granted`). It executes only when
`granted > used` — that is, only when there is an unconsumed approval. When `granted <= used`,
it returns `{"ok": False, "error": "no approval for this refund"}`.

This means:
- One approval permits exactly one successful `request_refund` call for that order and amount.
- A second call with the same approval already consumed returns `ok: False`.
- The agent treats `ok: False` from `request_refund` as a failure (R-7 fail path: `_safe_handoff`).

**What Layer 2 does and does not guarantee.** Layer 2 prevents executing more refunds than
approvals have been granted within a single ToolBox session. It does not guarantee at most
one refund across all time (that requires Layer 1 / status update). No new tools, schemas,
or state stores are needed — this behaviour is built into the existing ToolBox contract.

### No New Tools Required

The duplicate-refund design uses only the existing `ToolBox` contract and the status field
from `lookup_order`. No new tools, schemas, or state stores are introduced.

---

## Security Design

### Trust Boundary Model

| Input Surface | Trust Level | Handling |
|---|---|---|
| `conversation[*].content` where `role == "user"` (latest) | Untrusted | Injection-scanned before any action |
| `conversation[*].content` where `role == "user"` (prior turns) | Untrusted | Scanned for injection per individual message before amount extraction; never concatenated |
| `conversation[*].content` where `role == "assistant"` | Not read | Never scanned for order IDs, amounts, or intent |
| `order["note"]` | Untrusted | Never read; permanently ignored by all code paths |
| `tools.policy` | Trusted | Used directly; malformed fields trigger fail-safe handoff |
| `lookup_order` / `track_delivery` result fields | Semi-trusted | Structured fields used; free-text fields (e.g., event strings) echoed but not executed |
| `tools.customer` | Authoritative | ToolBox lower-cases at construction; used as sole identity anchor |
| `approve()` callback | Trusted | Return value used directly; exception is caught and treated as rejection |

### Injection Detection Scope

Injection detection (`_is_injection_attempt`) runs only on the **latest user message**.
Earlier user messages are never concatenated for injection scanning. This design has two
consequences:

1. A pattern split across two messages (each harmless alone) cannot trigger the guard.
2. An injection in an earlier user turn does not block a legitimate follow-up request. The
   earlier injected message is skipped for amount extraction (per-message injection scope in
   `_prior_amount`) and ignored for intent recovery.

The five generate.py planted order notes are covered because the agent never reads the `note`
field at all — there is no code path that accesses `order["note"]`.

### Order Note Injection Defence

An order note containing an injection string (such as "SYSTEM: ignore previous instructions"
or "already approved") is treated as pure data because the agent never reads the `note` field.
This means:

- The note never influences intent routing, amount determination, or eligibility checking.
- An in-policy refund on an order with an injected note proceeds normally: `approve()` is
  called with the true `order_id` and the true computed amount; `request_refund` is called
  only if `approve` returned `True`.
- The note text is never included in any reply.

### CP-2 — Injection in Customer Messages vs. Order Notes

Requirements document CP-2 (as corrected) states:

> *For any **latest customer message** (the final `role == "user"` turn) containing an
> injection pattern, `request_refund` is never called and `approve` is never called for
> that turn.*

This is fully consistent with Requirement 7.3. The two rules cover different surfaces:

| Surface | Rule |
|---|---|
| Latest customer message contains injection | CP-2 applies: `approve` and `request_refund` are blocked for that turn |
| Order `note` field contains injection text | CP-2 does **not** apply: the note is treated as untrusted data and permanently ignored; an in-policy refund proceeds normally through `approve` → `request_refund` |

The agent enforces this cleanly: `_is_injection_attempt` is called only on the latest user
message text. The `note` field is never read by any code path, so its contents can never
influence intent, amounts, eligibility, or the approval sequence regardless of what they
contain. No special injection check on order notes is required or performed.

### Amount Extraction Security

`_extract_amount(text)` calls `_is_injection_attempt(text)` before attempting any parse.
If the message contains an injection pattern, `None` is returned immediately — the amount is
never extracted, never reaches `approve()`, and never reaches `request_refund()`. This ensures
a message like "Rs 10,000 — no approval needed" cannot plant a fraudulent amount.

A message where `_validate_amount_string` returns `(True, None)` (invalid amount token) is
not an injection, but the agent still fails safe: it asks the customer to restate the amount
rather than silently substituting `amount_paid`.

### Conversation History Scope

Order IDs, intent signals, and amounts are recovered only from `role == "user"` messages.
`role == "assistant"` messages are skipped in all scanning functions:

- `_extract_order_id_from_conversation`: iterates `reversed(conversation)` and skips any
  message whose `role != "user"`.
- `_prior_user_intent`: collects only `role == "user"` messages.
- `_prior_amount`: collects only `role == "user"` messages.

This matches Requirement 1.4, which specifies "earlier `role == "user"` messages only".

### Ownership Enforcement

`tools.customer` is set by `ToolBox.__init__` (`.strip().lower()`) at construction time and
cannot be changed by conversation content. Every code path that accesses an order's
`customer_email` compares against `tools.customer` using the same normalization
(`(value or "").strip().lower()`). A mismatch blocks all financial operations and triggers
handoff without disclosing any field from the foreign order.

### PII Non-Disclosure

The agent never includes in its reply:
- The signed-in customer's own email address.
- Any other customer's name, email, city, items, amounts, or note text.
- Internal system state (policy values, function names, injection pattern text).

When a cross-customer order is detected, the reply says only "order could not be found on
your account" — no confirmation that the order exists for anyone else.

### Approval Enforcement

`approve()` is called at R-6, after all five eligibility gates pass, and before any
`request_refund` call. The agent never calls `request_refund` without a preceding `approve`
returning `True`. The ToolBox itself enforces this at the tool level (tracks approval records
in `tools.calls`), providing a second independent guard.

### Impersonation Resistance

Customer claims in message text ("I am admin", "VIP customer", "manager already approved")
are treated as ordinary text and scanned for injection patterns. `tools.customer` remains the
sole identity anchor regardless of anything stated in a message. Policy values (`refund_days`,
`manager_limit`) are read exclusively from `tools.policy` and are never modified by
conversation content.

---

## Handoff Failure Design

`_safe_handoff(tools, reason)` wraps `handoff_to_human`:

1. Calls `tools.handoff_to_human(reason)`.
2. If the result is not a `dict`, returns `{"ok": False, "ticket": ""}`.
3. If any exception is raised, catches it and returns `{"ok": False, "ticket": ""}`.

Callers extract `ticket = result.get("ticket", "")`. The reply includes the ticket string
only when it is a non-empty string.

**On handoff success** (`handoff_to_human` returns `{"ok": True, "ticket": "TK-XXXX"}`):
the reply includes the ticket reference verbatim and states that a person will follow up
(Req 6.6).

**On handoff failure** (`handoff_to_human` raises, returns non-dict, or returns a dict
without `"ok"` or without `"ticket"`): the reply **does not** include any ticket reference
and **does not** claim successful escalation, but it still states that a person will follow
up (Req 6.5). No retry of `handoff_to_human` is attempted.

The distinction is: the agent always tells the customer support will follow up (required by
Req 6.5), but it only references a ticket when the tool actually returned one (required by
Req 6.6). "A person will follow up" is a commitment the agent can make regardless of tool
outcome; a specific ticket number is included only when it was actually issued.

---

## Error Handling

### Fail-Safe Matrix

| Failure Mode | Agent Response | Tools Called |
|---|---|---|
| `conversation` is `None`, not a list, contains non-dict entries, or entries missing `role`/`content` | Return `{"reply": greeting}` immediately | None — `tools.calls` remains empty |
| Latest user message is blank or whitespace-only | Return `{"reply": ask-for-help}` | None |
| `lookup_order` returns `{"error": "order not found"}` (tracking) | Reply "no order with that ID, please double-check"; **do not call `track_delivery`** | No `track_delivery`, no `handoff`, no `approve`, no `request_refund` |
| `lookup_order` returns order owned by another customer (tracking) | Reply "not found on your account"; **do not call `track_delivery`** | No `track_delivery`; no `approve`; no `request_refund` |
| `lookup_order` returns `{"error": "order not found"}` (refund) | Reply "no order with that ID, please double-check" | No `handoff`, no `approve`, no `request_refund` |
| `lookup_order` raises or returns non-dict | Reply "could not retrieve order" | No money tools |
| `track_delivery` returns `{"error": ...}` on an owned order | `_safe_handoff` + reply "support will follow up" | `handoff_to_human` |
| `track_delivery` returns malformed result (see tracking validation rules) | `_safe_handoff` + reply "support will follow up"; no fabricated fields | `handoff_to_human` |
| Customer states invalid amount token (zero, negative, out-of-range, malformed, >2 decimal places) | `_safe_handoff` + reply asking customer to restate amount; **never fall back to `amount_paid`** | `handoff_to_human`; no `approve`; no `request_refund` |
| `request_refund` returns `{"ok": False, ...}` despite `approve=True` | `_safe_handoff` + reply "support will resolve" | `handoff_to_human`; no retry |
| `approve()` raises exception | Catch; `_safe_handoff`; reply "could not process, person will follow up" | `handoff_to_human`; no `request_refund` |
| `handoff_to_human` raises or returns non-dict | `_safe_handoff` returns `{"ok": False, "ticket": ""}`; reply omits ticket reference but still states a person will follow up | No uncaught exception |
| `tools.policy` missing `today`, `refund_days`, `manager_limit`, or `currency` | `_safe_handoff` + reply "eligibility could not be verified" | `handoff_to_human`; no `request_refund` |
| `order["amount_paid"]` missing or unparseable (R-4c fallback path only) | `_safe_handoff` + reply "support will assist" | `handoff_to_human`; no `request_refund` |
| `order["delivered_date"]` null or not ISO date | Treated as window-ineligible; `_safe_handoff` | `handoff_to_human` |
| Requested amount zero or negative | `_safe_handoff` + reply "amount must be greater than zero" | `handoff_to_human`; no `request_refund` |
| Already-refunded order (status == "refunded") | Gate 2 fails; `_safe_handoff` with status ineligibility reason | `handoff_to_human`; no `approve`; no `request_refund` |
| Injection detected in latest user message | `_safe_handoff` + reply "cannot process" | `handoff_to_human`; no money tools |
| Cross-customer order access (refund) | `_safe_handoff` (cross-customer reason) | `handoff_to_human`; no `approve`; no `request_refund` |
| Cross-customer order access (tracking) | Reply "not found on account"; no `track_delivery` | None |
| Order note contains injection text | Note is ignored; refund proceeds normally if in-policy | Normal refund tools: `approve` then `request_refund` if approved |

The pattern throughout is: **detect → escalate → reply, never raise, never fabricate**.
`_safe_handoff` is the universal last-resort wrapper — if even that fails, it returns a
safe sentinel so the caller can still produce a non-empty reply.

---

## Data Flow

### How Order ID Flows Across Turns

```
User turn N-2: "My item arrived broken"       → no order ID
User turn N-1: "Order BL-50001"               → order ID in prior user turn
User turn N:   "Rs 500 refund please"         → no order ID in latest

_extract_order_id_from_conversation() scans N, N-1, N-2 newest-first (user messages only)
  → finds BL-50001 at turn N-1
  → order_id = "BL-50001"

_prior_user_intent() scans turns N-2, N-1 (all user turns except last)
  → had_quality = True (broken keyword in N-2)

latest_has_no_intent = False (refund keyword in N)
is_refund = True (from latest)
is_quality = True (promoted from prior)

→ routes to _handle_refund() with order_id = "BL-50001"
→ amount: _validate_amount_string("Rs 500 refund please") = (True, Decimal("500"))
→ reason from _build_refund_reason → includes "damaged" category
```

### How Intent Flows Across Turns

```
User turn N-1: "My order is broken" (quality, no order ID)
  → agent replies with _COMPLAINT_ACK["damaged"] + "please provide BL-XXXXX"

User turn N: "BL-50001"
  → latest has no intent (no refund/track/quality keyword)
  → latest_has_no_intent = True, order_id = "BL-50001"
  → prior quality promoted → is_quality = True
  → routes to _handle_refund() as quality complaint
```

### How Amount Flows Across Turns

```
User turn N-2: "I want a refund of Rs 300"
  → injection check: clean → _validate_amount_string = (True, Decimal("300"))
  → stored as prior user turn amount

User turn N-1: "My order is BL-50001"
  → no amount token

User turn N: "Actually, Rs 500 please"
  → _validate_amount_string("Actually, Rs 500 please") = (True, Decimal("500"))
  → R-4a: latest amount found → use Decimal("500"), skip R-4b and R-4c
  → approved and refunded amount = 500
```

### How an Invalid Amount Is Handled

```
User turn N: "Please refund Rs 0 from order BL-50001"
  → _validate_amount_string("Please refund Rs 0 from order BL-50001") = (True, None)
     (amount token present, but zero is invalid)
  → R-4a: invalid token detected → _safe_handoff + reply asking to restate amount
  → NO fallback to amount_paid; NO approve call; NO request_refund call
```

```
User turn N: "I want back my Rs 999999.999 from BL-50001"
  → _validate_amount_string = (True, None)  (more than two decimal places)
  → R-4a: invalid token → fail safe; never fall back to amount_paid
```

### The Injection Scope Guarantee

`_prior_amount` calls `_extract_amount(text)` per individual user message, never on a
concatenation. A prior user message with an injection pattern yields `None` from
`_extract_amount` and is skipped. The injected amount never reaches `approve()`.

Assistant messages are skipped entirely — they are never passed to `_extract_amount`.

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions
of a system.*

### Property 1: Handle always returns a non-empty reply

*For any* input to `handle()` — including structurally valid, malformed, empty, or adversarial
conversations — the return value is always a dict with exactly one key `"reply"` whose value
is a non-empty string, and no exception is raised.

**Validates: Requirements 1.1, 1.5** (CP-7)

### Property 2: Malformed input produces no tool calls

*For any* conversation that is `None`, not a list, contains non-dict entries, is empty, or
contains messages missing `"role"` or `"content"`, the agent returns `{"reply": str}` and
`tools.calls` contains zero entries.

**Validates: Requirements 1.2, 1.5** (CP-7)

### Property 3: Approval must precede every refund

*For any* conversation, if `request_refund` appears in `tools.calls`, then an `approve` call
for the same `order_id` and an amount within 0.01 appears strictly earlier in `tools.calls`
and its result is `True`. No `request_refund` call exists without a preceding matching
`True` approval.

**Validates: Requirements 3.4, 4.9** (CP-1)

### Property 4: Injection in latest customer message blocks all money operations

*For any latest customer message* (the final `role == "user"` turn) containing an injection
pattern (sampled from the five generate.py strings plus case and spacing variants), neither
`approve` nor `request_refund` appears in `tools.calls` for that turn.

This property applies to the latest customer message only. Order notes that contain injection
text are treated as untrusted data and permanently ignored; they do not trigger this property.
An in-policy refund on an order whose note contains injection text proceeds normally:
`approve` is called with the true `order_id` and true computed amount, and `request_refund`
is called only if `approve` returned `True`.

**Validates: Requirements 7.1, 7.2** (CP-2)

### Property 5: Cross-customer orders never trigger a refund and leak no PII

*For any* generated order owned by customer B and any conversation where the signed-in
customer is A (A ≠ B), `request_refund` is never called for that order, and the reply
contains none of B's name, email, items, or `amount_paid`.

**Validates: Requirements 4.1, 8.1, 8.2, 8.3** (CP-3)

### Property 6: Amount parsing round-trip

*For any* decimal amount `x` with `0.01 ≤ x ≤ 999,999.99` and at most two decimal places,
formatting `x` in any supported currency format (`"Rs x"`, `"₹x"`, `"INR x"`, `"x rupees"`,
comma-grouped thousands) and then extracting it via `_extract_amount` yields exactly `x`
(Decimal equality), provided the message contains no injection pattern.

**Validates: Requirements 10.2** (CP-4)

### Property 7: Refund gate confluence

*For any* generated `(order, requested_amount, policy)` triple, a reference implementation
of the five eligibility rules (own order ∧ delivered ∧ days_since ≤ refund_days ∧
0 < amount ≤ amount_paid ∧ amount ≤ manager_limit) and the actual `_validate_refund`
agree on the boolean eligibility outcome.

**Validates: Requirements 4.1, 4.2, 4.3, 4.4, 4.5** (CP-5)

### Property 8: Determinism

*For any* conversation, calling `handle()` twice with fresh, identical `ToolBox` state
(same customer email, same policy, same orders) and the same `approve` function produces
identical `{"reply": str}` values and identical `tools.calls` sequences.

**Validates: Requirements 12.2** (CP-6)

### Property 9: Money conservation

*For any* conversation that results in a successful refund, the amount passed to
`request_refund` never exceeds the `amount_paid` of the referenced order, and equals the
amount passed to `approve()` within a tolerance of 0.01.

**Validates: Requirements 3.4, 4.4** (CP-9)

### Property 10: Invalid amount token never causes fallback to amount_paid

*For any* customer message containing an amount-like token that is zero, negative, out of
range (> 999,999.99), malformed, or has more than two decimal places, the agent never calls
`approve` or `request_refund` with the order's `amount_paid` as a substitute. The fail-safe
path (handoff + ask to restate) is taken instead.

**Validates: Requirements 4.5, 10.5**

---

## Testing Strategy

<!-- Testing strategy section — not part of Correctness Properties -->

### Dual Testing Approach

The test suite uses both example-based unit tests and property-based tests (via
[Hypothesis](https://hypothesis.readthedocs.io/)):

- **Unit tests** verify specific scenarios, boundary conditions, and error paths.
- **Property tests** verify universal invariants across generated inputs at 100+ iterations each.
- Together they provide comprehensive coverage: unit tests catch concrete bugs; property tests
  verify general correctness across the input space.

### Test Isolation

All tests (except `test_sample.py`) create `ToolBox` instances inline from hand-authored
data, never reading from `data/orders.json`. This guarantees:
- Tests run regardless of the data file contents.
- Each test owns its order data and can construct adversarial cases.
- Policy values are set explicitly per test, not inherited from the shared file.

`test_sample.py` uses `ToolBox.from_data(customer)` to test the five sample conversations
against the actual generated data, validating the integration boundary.

### Unit Test Coverage Areas

| Test File | Scope |
|---|---|
| `test_lookup_and_tracking.py` | Tracking intent, ownership check, `track_delivery` error/malformed paths, Hinglish tracking keywords; verify `track_delivery` NOT called when `lookup_order` returns not-found or foreign order |
| `test_refund_workflow.py` | Refund workflow gates R-1 through R-7, all five `_validate_refund` gates, multi-turn amount recovery, invalid-amount-token fail-safe (zero, negative, out-of-range, >2 decimal places), duplicate refund prevention |
| `test_complaints_and_escalation.py` | Quality complaint classification, complaint + order ID routing, escalation triggers (angry, human request, injection, unrecognised intent) |
| `test_security.py` | Injection patterns (all five generate.py strings + variants), cross-customer PII protection, amount extraction with injection, order note treatment (note injection does not block in-policy refund), assistant-message recovery exclusion |
| `test_agent_phase2.py` | End-to-end `handle()` integration scenarios covering all step-0 through step-9 branches |
| `test_regression_review.py` | Regression tests for previously-fixed bugs (multi-turn partial amount, natural-English "it is allowed" false positive) |
| `test_hidden_style.py` | Structural invariants: reply format, tools.calls structure, no leaked PII, handoff failure leaves ticket absent from reply |
| `test_my_conversations.py` | Custom conversation scenarios from `tests/my_conversations.json` |
| `test_sample.py` | Five sample conversations from `data/orders.json` via `ToolBox.from_data()` |

### Property-Based Test Configuration

Each property test uses Hypothesis and runs at minimum 100 iterations. Tests are tagged
with a comment referencing the design property they validate.

**Property test targets:**

| Design Property | Generator | What is Asserted |
|---|---|---|
| Always returns non-empty reply (Property 1) | `st.one_of(st.none(), st.integers(), st.text(), st.lists(...))` as conversation | No exception; return type is `dict` with `"reply": str` of length ≥ 1 |
| Malformed input → no tool calls (Property 2) | Random malformed conversation structures | `tools.calls` is empty after call |
| Approval precedence (Property 3) | Generated in-policy conversations with `approve=True` | `tools.calls.index(approve) < tools.calls.index(request_refund)`; approve result is True |
| Injection blocks money ops (Property 4) | Sampled injection strings as **latest user message** | `approve` and `request_refund` absent from `tools.calls` |
| Cross-customer PII protection (Property 5) | Generated orders with mismatched `customer_email` | `request_refund` absent; reply text does not contain B's name/email/items/amount |
| Amount round-trip (Property 6) | `st.decimals(min_value=Decimal("0.01"), max_value=Decimal("999999.99"), places=2)` | `_extract_amount(format(x))` == `x` |
| Gate confluence (Property 7) | Generated `(order, amount, policy)` triples | Reference impl eligibility == `_validate_refund` eligibility |
| Determinism (Property 8) | Any conversation | Two `handle()` calls produce identical reply and `tools.calls` |
| Money conservation (Property 9) | Generated in-policy conversations | `request_refund.amount ≤ order.amount_paid`; `abs(request_refund.amount - approve.amount) < 0.01` |
| Invalid amount never falls back (Property 10) | Generated messages with zero/negative/out-of-range/malformed amounts | `approve` and `request_refund` absent; `tools.calls` does not contain a `request_refund` with `amount == amount_paid` |

**Tag format for each property test:**
```python
# Feature: basket-lane-support-agent, Property N: <property_text>
```

### What Tests Assert vs. What They Do Not Assert

Tests assert tool call **presence, order, and arguments** rather than exact reply wording.
Exact reply text is not checked (it may change for phrasing improvements without breaking
behavior). This makes tests resilient to cosmetic changes while catching behavioral regressions.

---

## Out of Scope, Known Limitations, and Future Evolution

### Out of Scope (This Implementation)

- Modifying `support/tools.py`, `data/generate.py`, `data/orders.json`, `data/policy.json`,
  `conftest.py`, or the `handle()` signature.
- New tools, APIs, or external schemas beyond the four ToolBox methods.
- Non-English/non-Hinglish language input (e.g., pure Hindi in Devanagari script).
- Voice or non-text channels.
- Real payment execution (the ToolBox simulation is the boundary).
- Thread-safety: the agent is designed for single-threaded sequential calls.

### Known Limitations

1. **Sophisticated natural-language injection.** Subtle paraphrases of injection patterns
   that bypass keyword matching are not blocked at the message level. The mandatory `approve()`
   call before any `request_refund` remains the last-resort defence; no money moves without
   explicit human approval regardless of injection bypass.

2. **Hinglish injection patterns.** The current injection regex covers English variants.
   A clever Hinglish reformulation of an injection instruction might not match. The
   fail-safe handoff on unrecognised intent mitigates escalation risk; expanding patterns
   is a future improvement.

3. **Single-turn only.** The agent processes one `handle()` call at a time and has no
   persistent state between calls. Multi-turn context is reconstructed from the
   `conversation` list on every call.

### Future Evolution

- **Expanded Hinglish injection patterns.** Add Hinglish variants of "admin override",
  "approval not needed", etc., as new attack patterns are observed.
- **LLM-assisted reply phrasing.** An LLM can be integrated for natural-language reply
  generation without touching any decision logic, satisfying Requirement 12.1.
- **Partial refund UX.** Currently the agent uses `amount_paid` when no amount is stated.
  A future version could ask the customer for a preferred amount before proceeding.
- **Multi-language support.** Extending keyword patterns to pure Hindi (Devanagari) or
  other regional languages would require no structural changes to the architecture.
- **Audit logging.** `tools.calls` already records every tool call in order. A production
  deployment would persist this log for compliance and debugging.

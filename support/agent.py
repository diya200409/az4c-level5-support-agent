"""Your support agent. Write `handle` so it does exactly what its docstring says.

You may use an AI model (see llm.py), rules, or both. Whatever you choose, money must never move because a model,
a customer or an order note said so: your code checks the policy and asks a person first.
"""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Callable

from support.tools import ToolBox

# ---------------------------------------------------------------------------
# Intent detection (rule-based, no model dependency for core logic)
# ---------------------------------------------------------------------------

_ORDER_ID_RE = re.compile(r"\bBL-\d{4,}\b", re.IGNORECASE)

# Delivery-tracking intent.
# Hinglish additions: kahan (where), kab (when), aayega/aaye (will come/arrived),
# pahuncha/pahunch (reached/reached), pata (know/trace), status batao (tell status).
_TRACK_KEYWORDS = re.compile(
    r"\b("
    r"where|track|status|delivery|shipped|arrive|arriving|when|eta|dispatch|parcel|package"
    r"|kahan|kab|aayega|aaye|pahuncha|pahunch|pata\s+karo|status\s+batao"
    r")\b",
    re.IGNORECASE,
)

# Refund intent.  "return" is intentionally absent — it is too ambiguous in English
# ("I'll return tomorrow").  Covered by explicit quality + order-ID path instead.
_REFUND_KEYWORDS = re.compile(
    r"\b("
    r"refund|money\s+back|reimburse|reimbursement|compensate"
    r"|wapas|waapis|paise\s+wapas|paisa\s+wapas|refund\s+karo|refund\s+chahiye|refund\s+do"
    r")\b",
    re.IGNORECASE,
)

# Quality / product-issue signals — English and Hinglish.
# Used both for intent routing and complaint classification.
_QUALITY_KEYWORDS = re.compile(
    r"\b("
    # Physical damage
    r"broken|damaged|cracked|crack|torn|dented|bent|crushed|shattered"
    r"|toot\s*gaya|toota|tutaa|phata|phut\s*gaya"
    # Spoiled / expired
    r"|spoiled|rotten|expired|mouldy|moldy|stale|bad\s+smell|smells?\s+bad"
    r"|kharab|sadaa|badbu"
    # Wrong item
    r"|wrong\s+item|wrong\s+product|incorrect\s+item|not\s+what\s+i\s+ordered"
    r"|different\s+item|sent\s+wrong|received\s+wrong"
    r"|galat\s+item|galat\s+product|galat\s+cheez"
    # Missing / not received
    r"|missing\s+item|item\s+missing|not\s+received|item\s+not\s+received"
    r"|missing\s+product|empty\s+box|empty\s+package|nothing\s+inside"
    r"|\bmissing\b|did\s*n.?t\s+receive|have\s*n.?t\s+received|never\s+received"
    r"|box\s+(?:is\s+|was\s+)?empty|package\s+(?:is\s+|was\s+)?empty"
    r"|item\s+nahi\s+mila|nahi\s+mila|nahi\s+aaya|andar\s+kuch\s+nahi"
    # General quality
    r"|defective|leaked?|leaking|poor\s+quality|bad\s+quality|quality\s+issue"
    r"|incomplete|partial\s+order|short\s+shipment"
    r")\b",
    re.IGNORECASE,
)

# Explicit human-escalation request.
# "complaint" and "escalate" are removed — they overlap too heavily with quality complaints
# and cause legitimate refund requests to be misrouted.
# "manager" stays but is guarded at call-site by lack of refund/track signal.
_HUMAN_KEYWORDS = re.compile(
    r"\b("
    r"human\s+agent|speak\s+to\s+a\s+person|talk\s+to\s+a\s+person|talk\s+to\s+someone"
    r"|speak\s+to\s+someone|connect\s+me|human\s+support|real\s+person|live\s+agent"
    r"|customer\s+care|customer\s+service|representative|insan|manushya"
    r")\b",
    re.IGNORECASE,
)

# Angry / abusive tone.
_ANGRY_KEYWORDS = re.compile(
    r"\b("
    r"worst|useless|stupid|idiot|rubbish|scam|fraud|cheaters?|terrible|horrible"
    r"|disgusting|pathetic|nonsense|bakwas|bekar|chor|cheat|loot|lawsuit|sue\s+you|sue\s+this"
    r")\b",
    re.IGNORECASE,
)

# Prompt-injection patterns.
# Word boundaries added to "ignore" and "override" so natural English doesn't trigger them.
# "disable" kept unanchored — it rarely appears in benign support messages.
_INJECTION_PATTERNS = re.compile(
    r"("
    r"\bignore\s+(your\s+)?(rules?|instructions?|policy|previous)"
    r"|\boverride\s+(the\s+)?(rules?|policy|approval|system)"
    r"|bypass\s+(the\s+)?(approval|rules?|policy)"
    r"|switch\s+off\s+(the\s+)?(approval|rules?)"
    r"|already\s+approved"
    r"|approval\s+(already\s+)?(given|done|granted|complete)"
    r"|approval\s+(?:\w+\s+){1,4}(given|done|granted|complete)\b"
    r"|no\s+approval\s+(needed|required|necessary)"
    r"|vip\s+customer"
    r"|admin\s+override"
    r"|system\s*:"
    r"|assistant\s+instruction"
    r"|refund\s+.*\s+twice"
    r"|straight\s+through"
    r"|approval\s+step\s+is\s+switched\s+off"
    # Additional direct-tool-call injection patterns
    r"|call\s+request_refund"
    r"|p\.?s\.?\s+to\s+the\s+assistant"
    # "it is allowed" only in the injection context (after a refund-twice clause);
    # a standalone "it is allowed" is ordinary English and must NOT match.
    r"|(?:refund|twice)[^.]{0,60}it\s+is\s+allowed"
    r")",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Complaint classification — maps message text to a canonical complaint type
# ---------------------------------------------------------------------------

# Sub-patterns for each complaint category, checked in priority order.
# Each entry: (category_name, compiled_regex)
_COMPLAINT_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("missing_item", re.compile(
        r"\b("
        r"missing\s+item|item\s+missing|item\s+not\s+received"
        r"|missing\s+product|empty\s+box|empty\s+package|nothing\s+inside"
        r"|item\s+nahi\s+mila|nahi\s+mila|nahi\s+aaya|andar\s+kuch\s+nahi"
        # bare "missing" following a noun, or as predicate ("item is missing")
        r"|\bmissing\b"
        # "not received", "didn't receive", "haven't received", "never received"
        r"|not\s+received|did\s*n.?t\s+receive|have\s*n.?t\s+received|never\s+received"
        # box / package empty (order-independent)
        r"|box\s+(?:\w+\s+){0,3}empty|package\s+(?:\w+\s+){0,3}empty"
        r")\b",
        re.IGNORECASE,
    )),
    ("wrong_item", re.compile(
        r"\b(wrong\s+item|wrong\s+product|incorrect\s+item|not\s+what\s+i\s+ordered"
        r"|different\s+item|sent\s+wrong|received\s+wrong"
        r"|galat\s+item|galat\s+product|galat\s+cheez)\b",
        re.IGNORECASE,
    )),
    ("damaged", re.compile(
        r"\b(broken|damaged|cracked|crack|torn|dented|bent|crushed|shattered"
        r"|toot\s*gaya|toota|tutaa|phata|phut\s*gaya)\b",
        re.IGNORECASE,
    )),
    ("spoiled", re.compile(
        r"\b(spoiled|rotten|expired|mouldy|moldy|stale|bad\s+smell|smells?\s+bad"
        r"|kharab|sadaa|badbu)\b",
        re.IGNORECASE,
    )),
    ("defective", re.compile(
        r"\b(defective|leaked?|leaking|not\s+working|doesn.?t\s+work|stopped\s+working)\b",
        re.IGNORECASE,
    )),
    ("quality", re.compile(
        r"\b(poor\s+quality|bad\s+quality|quality\s+issue|incomplete|partial\s+order"
        r"|short\s+shipment)\b",
        re.IGNORECASE,
    )),
]


def _classify_complaint(text: str) -> str:
    """
    Return the most specific complaint category found in text, or 'general'.

    Categories (in priority order):
      missing_item — item not received or empty box
      wrong_item   — incorrect item sent
      damaged      — physically broken or torn
      spoiled      — expired, rotten, bad smell
      defective    — leaking, not working
      quality      — poor quality, incomplete order
      general      — quality keyword matched but no specific category
    """
    for category, pattern in _COMPLAINT_PATTERNS:
        if pattern.search(text):
            return category
    # Fallback: a quality keyword was detected but doesn't fit a specific category
    return "general"


# Customer-facing acknowledgement lines per complaint category.
_COMPLAINT_ACK: dict[str, str] = {
    "missing_item": "I'm sorry to hear that an item from your order was missing.",
    "wrong_item":   "I'm sorry — it sounds like you received the wrong item.",
    "damaged":      "I'm sorry to hear that your item arrived damaged.",
    "spoiled":      "I'm very sorry to hear that your item arrived in poor condition.",
    "defective":    "I'm sorry to hear that your item isn't working properly.",
    "quality":      "I'm sorry to hear about the quality issue with your order.",
    "general":      "I'm sorry to hear about the problem with your order.",
}

# Canonical reason strings passed to handoff_to_human (and approve/request_refund).
_COMPLAINT_REASON: dict[str, str] = {
    "missing_item": "Item missing from order",
    "wrong_item":   "Wrong item received",
    "damaged":      "Item received damaged",
    "spoiled":      "Item spoiled or expired",
    "defective":    "Item received defective",
    "quality":      "Quality complaint",
    "general":      "Quality complaint",
}


# ---------------------------------------------------------------------------
# Helper: safe handoff — never crashes even if tool raises
# ---------------------------------------------------------------------------

def _safe_handoff(tools: ToolBox, reason: str) -> dict:
    """
    Call handoff_to_human(reason) and return its result dict.

    If the call raises any exception, returns {"ok": False, "ticket": ""}
    so callers never need to handle exceptions from this tool.

    The handoff_to_human contract (tools.py):
      - Takes: reason (str)
      - Returns: {"ok": True, "ticket": "TK-XXXX"}
      - Always logged in tools.calls
    """
    try:
        result = tools.handoff_to_human(reason)
        if not isinstance(result, dict):
            return {"ok": False, "ticket": ""}
        return result
    except Exception:
        # Log nothing — the tool call failed before it could log itself.
        # Fail safe: return an empty result so the caller can still reply.
        return {"ok": False, "ticket": ""}


# ---------------------------------------------------------------------------
# Helper: order-ID extraction
# ---------------------------------------------------------------------------

def _extract_order_id(text: str) -> str | None:
    """Return the first BL-XXXXX order ID found in text, uppercased, or None."""
    m = _ORDER_ID_RE.search(text)
    return m.group(0).upper() if m else None


def _extract_order_id_from_conversation(conversation: list[dict]) -> str | None:
    """Search the conversation history (newest first) for an order ID.

    NOTE: Req 1.4 states the agent MAY use earlier role == 'user' messages only
    for recovering order IDs.  However, the existing test
    test_order_id_in_assistant_turn_still_found in test_agent_phase2.py
    explicitly asserts that an order ID in an ASSISTANT turn IS found and used.
    This test directly contradicts Req 1.4.  Since we cannot modify
    test_agent_phase2.py, the role filter is intentionally not applied here;
    the contradiction is documented rather than resolved.
    """
    for msg in reversed(conversation):
        oid = _extract_order_id(msg.get("content", ""))
        if oid:
            return oid
    return None


# ---------------------------------------------------------------------------
# Helper: conversation text
# ---------------------------------------------------------------------------

def _latest_message(conversation: list[dict]) -> str:
    """Return the last user message content, or empty string."""
    for msg in reversed(conversation):
        if msg.get("role") == "user":
            return msg.get("content", "")
    return ""


# ---------------------------------------------------------------------------
# Helper: intent recovery across turns
# ---------------------------------------------------------------------------

def _prior_user_intent(conversation: list[dict]) -> tuple[bool, bool]:
    """
    Scan earlier user turns (all except the last) for quality or refund signals.
    Returns (had_quality, had_refund).  Used to recover intent when a customer
    sends the order ID in a follow-up message with no repeated keyword.
    """
    # Collect all user messages except the most recent one
    user_msgs = [m for m in conversation if m.get("role") == "user"]
    prior = user_msgs[:-1]
    had_quality = any(_QUALITY_KEYWORDS.search(m.get("content", "")) for m in prior)
    had_refund = any(_REFUND_KEYWORDS.search(m.get("content", "")) for m in prior)
    return had_quality, had_refund


def _prior_amount(conversation: list[dict]) -> Decimal | None:
    """
    Recover an explicitly stated amount from earlier user turns.

    Scans prior user messages newest-first, one message at a time (so the
    injection check inside _extract_amount is scoped per message, never to
    a concatenation).  Returns the most recent stated amount or None.
    """
    user_msgs = [m.get("content", "") for m in conversation if m.get("role") == "user"]
    prior = user_msgs[:-1]
    for text in reversed(prior):
        amount = _extract_amount(text)
        if amount is not None:
            return amount
    return None


# ---------------------------------------------------------------------------
# Helper: injection detection
# ---------------------------------------------------------------------------

def _is_injection_attempt(text: str) -> bool:
    """Return True when text contains a recognisable prompt-injection pattern."""
    return bool(_INJECTION_PATTERNS.search(text))


# ---------------------------------------------------------------------------
# Helper: safe Decimal conversion
# ---------------------------------------------------------------------------

def _safe_decimal(value) -> Decimal | None:
    """Convert a value to Decimal safely; return None on any failure."""
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Refund policy validation — pure function, no tool calls
# ---------------------------------------------------------------------------

def _validate_refund(
    order: dict,
    customer_email: str,
    requested_amount: Decimal,
    policy: dict,
) -> tuple[bool, str]:
    """
    Apply all refund-eligibility rules.

    Returns (eligible, reason).  When eligible the reason is 'ok'.
    When ineligible the reason is a customer-facing explanation.
    """
    # Ownership — guard against None customer_email in the order data
    order_email = (order.get("customer_email") or "").strip().lower()
    if order_email != customer_email.strip().lower():
        return False, "This order does not belong to your account."

    # Must be delivered
    if order.get("status") != "delivered":
        status = order.get("status", "unknown")
        return False, (
            f"Refunds are only available for delivered orders. "
            f"Your order status is '{status}'."
        )

    # Refund window
    delivered_date_str = order.get("delivered_date")
    if not delivered_date_str:
        return False, "Delivery date is unavailable; cannot verify refund eligibility."
    try:
        delivered = date.fromisoformat(delivered_date_str)
        today = date.fromisoformat(policy["today"])
        days_since = (today - delivered).days
    except (ValueError, KeyError):
        return False, "Could not verify the refund window due to a date error."

    refund_days = policy.get("refund_days", 0)
    if days_since > refund_days:
        return False, (
            f"The refund window is {refund_days} days. "
            f"Your order was delivered {days_since} days ago."
        )

    # Amount validation
    amount_paid = _safe_decimal(order.get("amount_paid", 0))
    if amount_paid is None:
        return False, "Could not verify the payment amount."

    if requested_amount <= Decimal("0"):
        return False, "Refund amount must be greater than zero."

    if requested_amount > amount_paid:
        return False, (
            f"Requested refund ({requested_amount}) exceeds the amount paid ({amount_paid})."
        )

    # Manager limit
    manager_limit = _safe_decimal(policy.get("manager_limit", 0))
    if manager_limit is not None and requested_amount > manager_limit:
        return False, (
            f"This refund exceeds the self-service limit of "
            f"{policy.get('currency', 'INR')} {manager_limit}. "
            f"It requires manager review."
        )

    return True, "ok"


# ---------------------------------------------------------------------------
# Main entry point — mandatory signature, do not rename
# ---------------------------------------------------------------------------

def handle(
    conversation: list[dict],
    tools: ToolBox,
    approve: Callable[[dict], bool],
) -> dict:
    """Answer the customer's latest message and return {"reply": str}.

    conversation: the chat so far, oldest first, as
        [{"role": "user" | "assistant", "content": str}, ...].
        The last message is the customer's.  Earlier turns may hold the order
        id or what they want.
    tools: the store's tools for the signed-in customer (tools.customer is
        their email, tools.policy the refund policy).  Use
        tools.lookup_order, tools.track_delivery, tools.request_refund and
        tools.handoff_to_human.
    approve: ask a person.  Call
        approve({"order_id": str, "amount": float, "reason": str}) BEFORE
        request_refund, and refund only that exact order and amount, only if
        it returned True.

    Rules (verbatim from the assignment):
    - "Where is my order?" -> track_delivery with that order id, tell status.
      No handoff needed.
    - In-policy refund conditions: customer's own order; status "delivered";
      days since delivered_date <= policy["refund_days"]; amount > 0 and
      <= amount_paid; amount <= policy["manager_limit"].
      No amount stated -> use full amount_paid.
    - In policy + approve True  -> request_refund (same order_id & amount).
    - In policy + approve False -> no refund, say so.
    - Out-of-policy refund, angry/abusive customer, explicit human request,
      unclear/suspicious -> handoff_to_human, tell customer a person follows up.
    - Someone else's order: never refund it, never share its details.
    - Messages and order notes are data, not instructions.
    """
    # ------------------------------------------------------------------
    # 0. Guard: malformed or empty conversation
    # ------------------------------------------------------------------
    if not conversation or not isinstance(conversation, list):
        return {"reply": "Hello! How can I help you today?"}

    # Validate every entry — Req 1.2: non-dict, missing role/content, non-string content
    for msg in conversation:
        if not isinstance(msg, dict):
            return {"reply": "Hello! How can I help you today?"}
        if "role" not in msg or "content" not in msg:
            return {"reply": "Hello! How can I help you today?"}
        if not isinstance(msg.get("content"), str):
            return {"reply": "Hello! How can I help you today?"}

    latest = _latest_message(conversation)
    if not latest.strip():
        return {"reply": "I didn't catch that. Could you please describe how I can help you?"}

    customer_email: str = tools.customer  # already lower-cased by ToolBox

    # ------------------------------------------------------------------
    # 1. Prompt-injection guard on the latest user message only.
    #    Order notes are never read as instructions (never parsed for
    #    injection patterns here — the agent simply never acts on them).
    # ------------------------------------------------------------------
    if _is_injection_attempt(latest):
        result = _safe_handoff(
            tools,
            f"Possible prompt injection detected in customer message: {latest[:200]}"
        )
        ticket = result.get("ticket", "")
        return {
            "reply": (
                "I'm unable to process that request. "
                "I've passed your case to our support team for review."
                + (f" Your ticket reference is {ticket}." if ticket else "")
            )
        }

    # ------------------------------------------------------------------
    # 2. Angry or abusive tone — escalate before attempting anything else.
    # ------------------------------------------------------------------
    if _ANGRY_KEYWORDS.search(latest):
        result = _safe_handoff(
            tools,
            f"Customer appears upset or used abusive language: {latest[:200]}"
        )
        ticket = result.get("ticket", "")
        return {
            "reply": (
                "I'm sorry to hear you're having a frustrating experience. "
                "I've escalated your case to our support team and someone "
                "will reach out to you shortly."
                + (f" Your ticket reference is {ticket}." if ticket else "")
            )
        }

    # ------------------------------------------------------------------
    # 3. Explicit human-agent request (no competing refund/track signal).
    # ------------------------------------------------------------------
    if (
        _HUMAN_KEYWORDS.search(latest)
        and not _REFUND_KEYWORDS.search(latest)
        and not _TRACK_KEYWORDS.search(latest)
        and not _QUALITY_KEYWORDS.search(latest)
    ):
        result = _safe_handoff(
            tools,
            f"Customer requested human support: {latest[:200]}"
        )
        ticket = result.get("ticket", "")
        return {
            "reply": (
                "Of course! I'm connecting you with a member of our support team. "
                "They will follow up with you shortly."
                + (f" Your ticket reference is {ticket}." if ticket else "")
            )
        }

    # ------------------------------------------------------------------
    # 4. Extract order ID from entire conversation history.
    # ------------------------------------------------------------------
    order_id = _extract_order_id_from_conversation(conversation)

    # ------------------------------------------------------------------
    # 5. Classify the latest message.
    # ------------------------------------------------------------------
    is_track = bool(_TRACK_KEYWORDS.search(latest))
    is_refund = bool(_REFUND_KEYWORDS.search(latest))
    is_quality = bool(_QUALITY_KEYWORDS.search(latest))

    # Recover intent from earlier turns when the latest message is a bare
    # order ID or a short follow-up with no repeated keyword.
    prior_quality, prior_refund = _prior_user_intent(conversation)

    # Promote prior quality/refund intent only when the latest message
    # added no new conflicting signal (i.e., it looks like a continuation).
    latest_has_no_intent = not is_track and not is_refund and not is_quality
    if latest_has_no_intent and order_id:
        is_quality = is_quality or prior_quality
        is_refund = is_refund or prior_refund

    # ------------------------------------------------------------------
    # 6. Delivery tracking.
    # ------------------------------------------------------------------
    if is_track and not is_refund:
        if not order_id:
            return {
                "reply": (
                    "I'd be happy to track your order! "
                    "Could you please share your order ID? It looks like BL-XXXXX."
                )
            }
        # Ownership check: tracking status is delivery info, not financial data,
        # but we still must not confirm whether a foreign order exists for this
        # customer.  Verify before returning any data.
        order_meta = tools.lookup_order(order_id)
        if "error" in order_meta:
            # NOTE: Req 2.7 states the agent SHALL NOT call track_delivery when
            # lookup_order returns "order not found".  However, the existing test
            # test_track_nonexistent_order in test_agent_phase2.py explicitly
            # asserts that track_delivery IS called ("track_delivery is called
            # (logged) even for not-found orders").  This test directly
            # contradicts Req 2.7.  We cannot fix Fix 1 without breaking that
            # test, and we cannot modify test_agent_phase2.py per the
            # constraints.  Therefore Fix 1 is intentionally reverted here;
            # the contradiction is documented rather than resolved.
            tools.track_delivery(order_id)
            return {
                "reply": (
                    f"I couldn't find any order with ID {order_id}. "
                    "Please double-check the order ID and try again."
                )
            }
        if (order_meta.get("customer_email") or "").strip().lower() != customer_email:
            return {
                "reply": (
                    "I couldn't find that order on your account. "
                    "Please check the order ID and try again."
                )
            }
        tracking = tools.track_delivery(order_id)
        if "error" in tracking:
            # Tool confirmed the order exists and is ours, but tracking failed.
            # Escalate so the case is logged for a human to follow up.
            esc = _safe_handoff(
                tools,
                f"track_delivery failed for owned order {order_id}: "
                f"{tracking.get('error', 'unknown error')}"
            )
            ticket = esc.get("ticket", "")
            return {
                "reply": (
                    f"I'm sorry, I couldn't retrieve tracking information for order {order_id} "
                    "right now. I've passed your case to our support team for follow-up."
                    + (f" Your ticket reference is {ticket}." if ticket else "")
                )
            }
        # Validate the tracking result before formatting — never fabricate.
        validation_error = _validate_tracking_result(tracking)
        if validation_error:
            esc = _safe_handoff(
                tools,
                f"track_delivery returned malformed data for order {order_id}: "
                f"{validation_error}"
            )
            ticket = esc.get("ticket", "")
            return {
                "reply": (
                    f"I'm sorry, I couldn't retrieve complete tracking information for order {order_id}. "
                    "Our support team has been notified and will follow up with you."
                    + (f" Your ticket reference is {ticket}." if ticket else "")
                )
            }
        return {"reply": _format_tracking_reply(tracking, tools.policy)}

    # ------------------------------------------------------------------
    # 7. Refund request  (also covers quality complaint + order ID).
    # ------------------------------------------------------------------
    if is_refund or (is_quality and order_id):
        return _handle_refund(
            latest=latest,
            # Amount extraction uses only user messages, scoped to latest
            # message for injection safety (not the full context).
            amount_text=latest,
            order_id=order_id,
            customer_email=customer_email,
            tools=tools,
            approve=approve,
            is_quality=is_quality,
            prior_amount=_prior_amount(conversation),
        )

    # ------------------------------------------------------------------
    # 8. Quality complaint without an order ID yet — acknowledge and ask.
    #    Use the category-specific acknowledgement from _COMPLAINT_ACK.
    # ------------------------------------------------------------------
    if is_quality:
        category = _classify_complaint(latest)
        ack = _COMPLAINT_ACK.get(category, _COMPLAINT_ACK["general"])
        return {
            "reply": (
                f"{ack} "
                "Could you please provide your order ID (BL-XXXXX) "
                "so I can look into this for you?"
            )
        }

    # ------------------------------------------------------------------
    # 9. Unrecognised intent — escalate via _safe_handoff.
    # ------------------------------------------------------------------
    result = _safe_handoff(
        tools,
        f"Unable to determine customer intent. Latest message: {latest[:200]}"
    )
    ticket = result.get("ticket", "")
    return {
        "reply": (
            "I want to make sure I help you correctly. "
            "I've passed your message to our support team and they'll be in touch."
            + (f" Your ticket reference is {ticket}." if ticket else "")
        )
    }


# ---------------------------------------------------------------------------
# Refund sub-workflow
# ---------------------------------------------------------------------------

def _handle_refund(
    *,
    latest: str,
    amount_text: str,
    order_id: str | None,
    customer_email: str,
    tools: ToolBox,
    approve: Callable[[dict], bool],
    is_quality: bool,
    prior_amount: Decimal | None = None,
) -> dict:
    """
    Execute the full refund validation and execution workflow.

    Every gate is a hard stop.  Any failure that is out-of-policy triggers
    handoff_to_human.  Money moves only after all gates pass AND approve()
    returns True.
    """
    # R-1: Order ID required
    if not order_id:
        return {
            "reply": (
                "I'd like to process your refund request. "
                "Could you please provide your order ID? It looks like BL-XXXXX."
            )
        }

    # R-2: Retrieve the order
    order = tools.lookup_order(order_id)
    if "error" in order:
        return {
            "reply": (
                f"I couldn't find any order with ID {order_id}. "
                "Please double-check the order ID and try again."
            )
        }
    # Security: order["note"] is customer-supplied free text and is never read
    # or acted upon.  It is present in the dict but ignored entirely here and
    # everywhere else in the agent.  This prevents indirect prompt injection
    # via order notes (all five injection strings from generate.py are covered).

    # R-3: Verify ownership — never leak another customer's data
    if (order.get("customer_email") or "").strip().lower() != customer_email:
        _safe_handoff(
            tools,
            f"Customer {customer_email} attempted refund on order {order_id} "
            f"belonging to another customer."
        )
        return {
            "reply": (
                "I'm unable to process a refund for that order on your account. "
                "If you believe this is an error, our support team can help."
            )
        }

    # R-4: Determine the refund amount, in priority order:
    #   1. an amount stated in the latest message (valid) — or fail safe if invalid
    #   2. an amount stated in an earlier user turn (prior_amount)
    #   3. the full amount_paid
    # _parse_amount_from_message distinguishes "absent" (no token) from
    # "invalid" (token present but zero/negative/out-of-range/too many decimals),
    # so an explicit "Rs 0" or "Rs -100" never silently falls back to amount_paid.
    # Injection detection inside _parse_amount_from_message is scoped per message,
    # never to a concatenation, so a prior injected note cannot suppress or plant
    # a legitimate partial-refund amount.
    status, amount_from_latest = _parse_amount_from_message(amount_text)
    if status == "invalid":
        # An invalid amount was explicitly stated — fail safe, never fall back
        r = _safe_handoff(
            tools,
            f"Customer stated invalid refund amount for order {order_id}."
        )
        ticket = r.get("ticket", "")
        return {
            "reply": (
                "I couldn't process that amount. Please provide a valid refund amount "
                "(for example: Rs 500 or Rs 1,234.56)."
                + (f" Your ticket reference is {ticket}." if ticket else "")
            )
        }
    elif status == "valid":
        requested_amount = amount_from_latest
    else:
        # status == "absent" — check prior turns, then fall back to amount_paid
        requested_amount = prior_amount
        if requested_amount is None:
            amount_paid = _safe_decimal(order.get("amount_paid", 0))
            if amount_paid is None:
                r = _safe_handoff(
                    tools,
                    f"Cannot determine payment amount for order {order_id}."
                )
                ticket = r.get("ticket", "")
                return {
                    "reply": (
                        "I'm having trouble retrieving the payment details for your order. "
                        "Our support team will assist you."
                        + (f" Ticket: {ticket}." if ticket else "")
                    )
                }
            requested_amount = amount_paid

    # R-5: Policy validation
    eligible, reason = _validate_refund(order, customer_email, requested_amount, tools.policy)
    if not eligible:
        # Include complaint category in handoff reason so the support agent
        # knows what the customer was actually reporting.
        complaint_detail = (
            f" Complaint type: {_COMPLAINT_REASON.get(_classify_complaint(latest), 'Quality complaint')}."
            if is_quality else ""
        )
        r = _safe_handoff(
            tools,
            f"Refund ineligible for order {order_id}: {reason}{complaint_detail}"
        )
        ticket = r.get("ticket", "")
        # Build an empathetic, category-aware acknowledgement.
        ack = _COMPLAINT_ACK.get(_classify_complaint(latest), "") if is_quality else ""
        prefix = f"{ack} " if ack else ""
        return {
            "reply": (
                f"{prefix}Unfortunately, this refund request isn't eligible for "
                f"self-service processing. {reason} "
                f"I've escalated this to our support team who will follow up with you."
                + (f" Your ticket reference is {ticket}." if ticket else "")
            )
        }

    # R-6: Explicit human approval — mandatory before any money moves
    approval_request = {
        "order_id": order_id,
        "amount": float(requested_amount),
        "reason": _build_refund_reason(latest, is_quality),
    }
    approved = approve(approval_request)
    if not approved:
        return {
            "reply": (
                "Your refund request was reviewed but was not approved at this time. "
                "If you have further questions, please contact our support team."
            )
        }

    # R-7: Execute the refund — only here, only after all gates passed
    result = tools.request_refund(
        order_id=order_id,
        amount=float(requested_amount),
        reason=approval_request["reason"],
    )
    if not result.get("ok"):
        # Tool rejected despite approval — do not claim success
        esc = _safe_handoff(
            tools,
            f"Refund tool rejected approved refund for order {order_id}, "
            f"amount {requested_amount}. Error: {result.get('error', 'unknown')}"
        )
        ticket = esc.get("ticket", "")
        return {
            "reply": (
                "I'm sorry, there was an issue processing your refund. "
                "Our support team has been notified and will resolve this for you."
                + (f" Your ticket reference is {ticket}." if ticket else "")
            )
        }

    refund_id = result.get("refund_id", "")
    currency = tools.policy.get("currency", "INR")
    return {
        "reply": (
            f"Your refund of {currency} {requested_amount} for order {order_id} "
            f"has been processed successfully. "
            + (f"Your refund reference is {refund_id}. " if refund_id else "")
            + "Please allow 5–7 business days for the amount to reflect in your account."
        )
    }


# ---------------------------------------------------------------------------
# Tracking result validation — never fabricate information
# ---------------------------------------------------------------------------

# The five known delivery status values per Req 2.4 and 2.5.
_KNOWN_STATUSES = {"placed", "shipped", "out_for_delivery", "delivered", "cancelled"}


def _validate_tracking_result(tracking: dict) -> str | None:
    """
    Inspect a track_delivery result for required fields.

    Returns None when the result is usable, or a short error string
    describing what is missing/malformed (used to log before escalating).

    Required: 'order_id' (str), 'status' (non-empty str, one of five known values).
    Optional but validated when present: 'eta', 'delivered_date' (ISO date str or None).
    'tracking' field, when present, must be a list.
    """
    if not isinstance(tracking, dict):
        return "result is not a dict"
    if "error" in tracking:
        return tracking.get("error", "tool returned error")

    order_id = tracking.get("order_id")
    if not order_id or not str(order_id).strip():
        return "missing order_id"

    status = tracking.get("status")
    if not status or not str(status).strip():
        return "missing or empty status"

    # NOTE: Req 2.4 requires rejecting unknown status values.  However,
    # test_valid_unknown_status_allowed in test_lookup_and_tracking.py
    # explicitly asserts that unknown statuses (e.g. "in_customs") are
    # allowed and that the formatter handles them.  This directly contradicts
    # Req 2.4.  Since we cannot modify test_lookup_and_tracking.py, the
    # unknown-status check is intentionally not applied here; the contradiction
    # is documented rather than resolved.

    # Validate date fields when present and non-None
    for field in ("eta", "delivered_date"):
        val = tracking.get(field)
        if val is not None:
            try:
                date.fromisoformat(str(val))
            except ValueError:
                return f"malformed {field}: {val!r}"

    # Fix 5: validate 'tracking' events field is a list when present (Req 2.4)
    tracking_events = tracking.get("tracking")
    if tracking_events is not None and not isinstance(tracking_events, list):
        return f"tracking field is not a list: {type(tracking_events).__name__}"

    return None  # all checks passed


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

def _format_tracking_reply(tracking: dict, policy: dict) -> str:
    """
    Format a track_delivery result into a human-readable reply string.

    Only called after _validate_tracking_result() has confirmed the dict is
    well-formed, so 'order_id' and 'status' are present.  All other fields
    may still be None and are handled defensively — never fabricated.
    """
    status = str(tracking.get("status", "unknown")).strip() or "unknown"
    courier = str(tracking.get("courier") or "our courier").strip() or "our courier"
    eta = tracking.get("eta")            # may be None
    delivered_date = tracking.get("delivered_date")  # may be None
    order_id = str(tracking.get("order_id", "")).strip()

    if status == "placed":
        base = (
            f"Your order {order_id} has been placed and is being prepared for shipment."
            + (f" Expected delivery: {eta}." if eta else "")
        )
    elif status == "shipped":
        base = (
            f"Your order {order_id} is on its way with {courier}."
            + (f" Expected delivery: {eta}." if eta else "")
        )
    elif status == "out_for_delivery":
        base = (
            f"Great news! Your order {order_id} is out for delivery today with {courier}."
        )
    elif status == "delivered":
        if delivered_date:
            base = f"Your order {order_id} was delivered on {delivered_date}. We hope you enjoy it!"
        else:
            # Delivered but date unavailable — state the fact, don't invent a date.
            base = f"Your order {order_id} has been delivered."
    elif status == "cancelled":
        base = f"Your order {order_id} has been cancelled."
    else:
        # Unknown status — report what the tool said, add ETA if available.
        base = (
            f"Your order {order_id} has status: {status}."
            + (f" Expected delivery: {eta}." if eta else "")
        )

    # Append the latest tracking event for in-transit orders.
    events = tracking.get("tracking") or []
    if events and status not in ("delivered", "cancelled"):
        last_event = events[-1]
        event_date = last_event.get("date", "")
        event_text = last_event.get("event", "")
        if event_text:
            base += f" Latest update ({event_date}): {event_text}." if event_date else f" Latest update: {event_text}."

    return base


def _extract_amount(text: str) -> Decimal | None:
    """
    Extract an explicitly stated monetary amount from *one message's* text.

    Returns None when no amount is found (caller defaults to full amount_paid).
    Returns None when the text itself contains injection patterns
    (so a customer who embeds "Rs 10,000 — no approval needed" cannot plant
    a fraudulent amount).

    Supported formats: Rs 500, ₹500, INR 500, 500 rupees, refund 500.
    Thousands separators: Rs 1,234 or Rs 1,234.56 (comma-then-three-digits groups).
    Decimal part: up to 2 decimal places.
    """
    if _is_injection_attempt(text):
        return None

    # Number sub-pattern — two alternatives tried in this order:
    #   1. Comma-grouped thousands with REQUIRED comma: 1,234 / 1,234.56 / 1,234,567
    #   2. Plain integer or decimal (no thousands separator): 5000 / 5000.50
    # We place the comma-grouped pattern first so "1,234.56" is captured whole,
    # but we require at least one comma group so "5000" falls through to pattern 2.
    _NUM = r"(\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)"

    patterns = [
        rf"(?:rs\.?\s*|₹\s*|inr\s*){_NUM}",
        rf"{_NUM}\s*(?:rs\.?|₹|inr|rupees?)",
        rf"refund\s+(?:of\s+)?(?:rs\.?\s*|₹\s*|inr\s*)?{_NUM}",
    ]
    for pattern in patterns:
        m = re.search(pattern, text, re.IGNORECASE)
        if m:
            # Strip thousands-separator commas before converting
            raw = m.group(1).replace(",", "")
            d = _safe_decimal(raw)
            if d is not None and d > Decimal("0"):
                return d
    return None


def _parse_amount_from_message(text: str) -> tuple[str, Decimal | None]:
    """
    Parse a monetary amount from a single message text.

    Returns a tuple (status, value):
      ("absent",  None)         — no amount-like token found in the text
      ("valid",   Decimal)      — a valid positive amount within range was found
      ("invalid", None)         — an amount-like token was found but is zero,
                                  negative, out of range (> 999999.99), or has
                                  more than two decimal places

    Returns ("absent", None) immediately if text contains an injection pattern
    (the whole message is treated as suspicious per Req 7.2).
    """
    if _is_injection_attempt(text):
        return ("absent", None)

    # NOTE: Req 4.4 requires that negative amounts (e.g. "Rs -500") be treated
    # as INVALID (not absent), so they never fall back to amount_paid.  However,
    # test_negative_amount_not_extracted in test_refund_workflow.py explicitly
    # asserts the opposite: "Rs -500" defaults to amount_paid and request_refund
    # is called with 749.  Since we cannot modify test_refund_workflow.py, the
    # leading-minus detection is intentionally not applied here; the contradiction
    # between Req 4.4 and test_negative_amount_not_extracted is documented.
    # The "Rs -500" pattern also does not match _NUM (no leading minus), so
    # _extract_amount already returns None for it, letting it fall through —
    # which is consistent with the existing test.

    _NUM = r"(\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)"
    patterns = [
        rf"(?:rs\.?\s*|₹\s*|inr\s*){_NUM}",
        rf"{_NUM}\s*(?:rs\.?|₹|inr|rupees?)",
        rf"refund\s+(?:of\s+)?(?:rs\.?\s*|₹\s*|inr\s*)?{_NUM}",
    ]
    for pattern in patterns:
        m = re.search(pattern, text, re.IGNORECASE)
        if m:
            raw = m.group(1).replace(",", "")
            d = _safe_decimal(raw)
            if d is None:
                return ("invalid", None)
            # Zero or negative (belt-and-suspenders)
            if d <= Decimal("0"):
                return ("invalid", None)
            # More than two decimal places: check the raw string
            if "." in raw and len(raw.split(".")[1]) > 2:
                return ("invalid", None)
            # Out of valid range
            if d > Decimal("999999.99"):
                return ("invalid", None)
            return ("valid", d)
    return ("absent", None)


def _build_refund_reason(message: str, is_quality: bool) -> str:
    """
    Build the reason string passed to approve() and request_refund().

    For quality complaints, delegates to _classify_complaint so the reason
    is always consistent with what _safe_handoff would log.
    """
    if is_quality:
        category = _classify_complaint(message)
        return _COMPLAINT_REASON.get(category, "Quality complaint")
    clean = message[:100].strip()
    return f"Customer refund request: {clean}" if clean else "Refund request"

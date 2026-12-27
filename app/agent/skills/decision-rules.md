---
name: decision-rules
description: Which outcome to choose for a row and what each one needs. Unlocks save_decisions.
tools: save_decisions
---
| Outcome | Use when | Needs |
|---|---|---|
| `accept_code` | The candidate matches the traced steps | nothing more |
| `correct` | The steps show a different rule from the candidate | `logic`, and `sources` when there are any; `evidence` ids from this row's trace |
| `not_mapped` | No active step gives the field a value | `reason`; not allowed when an active step writes it |
| `missing_dependency` | The value comes from a service or package that is not in the upload | `reason` naming that service or its package |
| `needs_review` | The steps do not settle it, or the rule rests on an assumption | `reason` saying what a person must check |

- Prefer `accept_code` when the candidate is right, even if the wording could be nicer.
- `correct` changes the rule, not the style. Every field, service and value you write must appear in the row's trace.
- Never use general SAP or webMethods knowledge as evidence. A similar field name is not evidence.
- A translation object's values are kept outside the flow. That alone is not a missing dependency: the rule "translated with object X" is complete.
- After three rejected decisions a row is closed as `needs_review`.

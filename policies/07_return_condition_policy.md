---
doc: 07_return_condition_policy.md
effective_date: 2025-01-15
---

# Return Condition Policy

## Section 7.1 - Original Packaging Requirement
Non-defective delivered items must be returned in their original packaging (`has_original_packaging = 1`). Missing original packaging blocks a non-defective return regardless of customer tier or delivery day count. A verified defect (`is_defective = 1`) overrides the missing packaging restriction.

## Section 7.2 - Hygiene Item Restrictions
Personal-care and hygiene items that have been opened (`is_hygiene = 1` and `is_opened = 1`) are blocked from non-defective returns for health and safety compliance. Unopened hygiene items follow standard return rules. A verified defect (`is_defective = 1`) overrides the opened hygiene restriction.

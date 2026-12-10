"""The week planner. P1 ships the code-only plan (tech-design 6.3); P2 adds the model pick,
retries and relaxations (prd 5.3) on top of it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from app import rules
from app.rules import Context, Meal


@dataclass(frozen=True)
class CodePlan:
    meals: list[Meal]
    unfilled: list[tuple[date, str]]


def code_plan(ctx: Context, monday: date, locked: Sequence[Meal] = ()) -> CodePlan:
    """One main per slot, Monday to Saturday, by score (prd 5.3 step 3).

    Locked meals are kept as given (inputs, never outputs). A slot with no candidate is
    listed in `unfilled`; relaxing rules for it is P2's job (prd 5.3 step 5).
    """
    locked_by_slot: dict[tuple[date, str], list[Meal]] = {}
    for meal in locked:
        locked_by_slot.setdefault((meal.date, meal.slot), []).append(meal)
    meals: list[Meal] = []
    unfilled: list[tuple[date, str]] = []
    for day, slot in rules.week_slots(monday):
        kept = locked_by_slot.get((day, slot))
        if kept:
            meals.extend(kept)
            continue
        # Later locked meals count for the repeat gap too, so a pick can't clash with them.
        context_meals = meals + [m for m in locked if m not in meals]
        options = rules.candidates(ctx, day, slot, context_meals)
        if not options:
            unfilled.append((day, slot))
            continue
        best = max(options, key=lambda d: (rules.score(ctx, d, day, context_meals), -d))
        meals.append(Meal(date=day, slot=slot, position=0, dish_id=best))
    return CodePlan(meals=meals, unfilled=unfilled)

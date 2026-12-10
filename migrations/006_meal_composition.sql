-- 006_meal_composition (P2, prd 5.2 rule 8, tech-design 6.5 "Sides"): a main names the side
-- kind it needs, a side names its kind. NULL on a main: no required side (up to 2 of any
-- kind); NULL on a side: never a paired side. Forward-only: never edit this file.
ALTER TABLE dishes ADD COLUMN needs_side TEXT
    CHECK (needs_side IS NULL OR needs_side IN ('veg', 'curry', 'chutney'));
ALTER TABLE dishes ADD COLUMN side_kind TEXT
    CHECK (side_kind IS NULL OR side_kind IN ('veg', 'curry', 'chutney'));

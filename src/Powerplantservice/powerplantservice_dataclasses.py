from dataclasses import dataclass
from typing import List

@dataclass
class DayAheadGridDriverOutput:
    power_limit_plan_DA : list[float] | None = None
    mandated_min_power_draw_DA : list[float] | None = None
    carbon_intensity_plan_DA : list[float] | None = None
    carbon_free_plan_DA : list[float] | None = None
    electricity_price_plan_DA : list[float] | None = None

@dataclass
class PlantDispatchOutput:
    actual_power_w : float | None = None
    actual_power_limit_ID : float | None = None
    actual_carbon_intensity_ID : float | None = None
    actual_carbon_free_pct_ID : float | None = None
    mandated_min_power_draw_ID : float | None = None
    actual_electricity_price_ID : float | None = None


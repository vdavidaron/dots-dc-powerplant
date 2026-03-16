from dataclasses import dataclass
from typing import List

@dataclass
class PlantDispatchOutput:
    actual_power_w : float | None = None


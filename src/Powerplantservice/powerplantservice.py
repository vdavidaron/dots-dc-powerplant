from datetime import datetime
from esdl import esdl
import helics as h
from dots_infrastructure.DataClasses import EsdlId, TimeStepInformation
from dots_infrastructure.CalculationServiceHelperFunctions import get_single_param_with_name, get_vector_param_with_name
from dots_infrastructure.Logger import LOGGER
from esdl import EnergySystem
import logging

from .powerplantservice_base import PowerPlantServiceBase
from .powerplantservice_dataclasses import PlantDispatchDataClass
from dots_infrastructure import CalculationServiceHelperFunctions

class Powerplantservice(PowerplantserviceBase):

    def __init__(self):
        super().__init__()
        # Dictionary to store the capacity limits for each PowerPlant
        self.plant_capacities = {}

    def init_calculation_service(self, energy_system: esdl.EnergySystem):
        super().init_calculation_service(energy_system)
        LOGGER.info("Initializing Power Plant / Grid Service states...")
        
        # Build a quick lookup dictionary for all items in the ESDL topology
        all_assets = {item.id: item for item in energy_system.eAllContents() if hasattr(item, 'id')}

        for esdl_id in self.simulator_configuration.esdl_ids:
            # Default fallback capacity: 10,000,000 W (10 MW)
            max_power_w = 10000000.0 
            
            # Find the specific asset in the ESDL and read its configured power
            asset = all_assets.get(esdl_id)
            if asset and isinstance(asset, esdl.PowerPlant):
                if asset.power:
                    # Convert kW from ESDL script to standard Watts
                    max_power_w = asset.power * 1000.0 
                    
            self.plant_capacities[esdl_id] = max_power_w
            LOGGER.info(f"PowerPlant {esdl_id} initialized with max capacity: {max_power_w} W")

    def plant_dispatch(self, param_dict: dict, simulation_time: datetime, time_step_number: TimeStepInformation, esdl_id: EsdlId, energy_system: esdl.EnergySystem):
        
        # 1. Retrieve the requested power from the network balancer
        requested_power_w = CalculationServiceHelperFunctions.get_single_param_with_name(param_dict, "network_power_allocation_w")
        if requested_power_w is None:
            requested_power_w = 0.0

        # 2. Get the physical limits of this specific plant/grid connection
        max_capacity_w = self.plant_capacities[esdl_id]

        # 3. Apply constraints (Cannot generate more than max capacity, cannot absorb more than max capacity)
        # Note: Depending on your exact grid contract, import limit and export limit might be different. 
        # Here we assume a symmetrical grid connection.
        actual_power_w = max(min(requested_power_w, max_capacity_w), -max_capacity_w)

        # 4. Write to InfluxDB for monitoring/dashboards
        self.influx_connector.set_time_step_data_point(esdl_id, "Actual_Power_W", simulation_time, actual_power_w)

        # 5. Output the actual power provided/absorbed to the co-simulation
        return PlantDispatchDataClass(
            actual_power_w=actual_power_w
        )
    
if __name__ == "__main__":

    helics_simulation_executor = Powerplantservice()
    helics_simulation_executor.start_simulation()
    helics_simulation_executor.stop_simulation()

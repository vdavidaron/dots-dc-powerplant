import os
import json
import random
import logging
import math
from datetime import datetime, timedelta, timezone
from influxdb import InfluxDBClient

from esdl import esdl
import helics as h
from dots_infrastructure.DataClasses import EsdlId, TimeStepInformation
from dots_infrastructure.CalculationServiceHelperFunctions import get_single_param_with_name
from dots_infrastructure.Logger import LOGGER
from esdl import EnergySystem

from powerplantservice_base import PowerplantserviceBase
from powerplantservice_dataclasses import DayAheadGridDriverOutput, PlantDispatchOutput

LOGGER = logging.getLogger(__name__)

class Powerplantservice(PowerplantserviceBase):

    def __init__(self):
        super().__init__()
        self.background_load_data = {}  # { dt : load_value_in_W }
        self.plant_parameters = {} 

    def init_calculation_service(self, energy_system: esdl.EnergySystem):
        super().init_calculation_service(energy_system)
        LOGGER.info("Initializing Transformer Grid Monitor (Realistic v2.1)...")
        
        # 1. PARSE ESDL
        for esdl_id in self.simulator_configuration.esdl_ids:
            # Default to 5MW if missing
            capacity_w = 5_000_000.0
            min_load_w = -5_000_000.0
            efficiency = 1.0
            
            esdl_plant = self.esdl_obj_mapping.get(esdl_id)
            if esdl_plant is not None:
                if getattr(esdl_plant, 'power', 0.0) > 0:
                    capacity_w = float(esdl_plant.power)
                if getattr(esdl_plant, 'minLoad', None) is not None:
                    min_load_w = float(esdl_plant.minLoad)
                else:
                    min_load_w = -capacity_w
                if getattr(esdl_plant, 'efficiency', 0.0) > 0:
                    efficiency = float(esdl_plant.efficiency)
                    
            self.plant_parameters[esdl_id] = {
                "capacity_w": capacity_w,
                "min_load_w": min_load_w,
                "efficiency": efficiency
            }
            LOGGER.info(f"[ESDL] Grid {esdl_id}: {capacity_w/1e6:.1f}MW cap, {min_load_w/1e6:.1f}MW min")

        # 2. Setup InfluxDB
        self.influx_host = os.environ.get('INFLUXDB_HOST', 'influxdb')
        self.influx_port = int(os.environ.get('INFLUXDB_PORT', 8086))
        self.read_database = os.environ.get('INFLUXDB_NAME', 'GO-e')
        
        self._prefetch_transformer_data()
        
        if not self.background_load_data:
            LOGGER.warning("No background load found. Using stochastic model.")

    def _prefetch_transformer_data(self):
        try:
            client = InfluxDBClient(host=self.influx_host, port=self.influx_port, 
                                    username=os.environ.get('INFLUXDB_USER', 'admin'), 
                                    password=os.environ.get('INFLUXDB_PASSWORD', 'admin'), 
                                    database=self.read_database)
            result = client.query('SELECT "background_w" FROM "transformer_background"')
            for point in result.get_points():
                dt = datetime.fromisoformat(point['time'].replace('Z', '+00:00'))
                self.background_load_data[dt] = float(point['background_w'])
        except Exception as e:
            LOGGER.warning(f"Transformer pre-fetch failed: {e}")

    def _get_background_load_w(self, t):
        if t.tzinfo is None: t = t.replace(tzinfo=timezone.utc)
        hour_key = t.replace(minute=0, second=0, microsecond=0)
        
        if hour_key in self.background_load_data:
            return self.background_load_data[hour_key]
        
        # Stochastic fallback: Assume transformer is 30% loaded on average
        # Mean 30% of 5MW = 1.5MW
        return 1_500_000.0 * (1.0 + 0.2 * random.gauss(0, 1))

    def plant_dispatch(self, param_dict: dict, simulation_time: datetime, time_step_number: TimeStepInformation, esdl_id: EsdlId, energy_system: esdl.EnergySystem):
        # We don't register inputs in base class to avoid deadlocks.
        requested_power_w = 0.0
        for k, v in param_dict.items():
            if "grid_allocation_w" in k:
                requested_power_w = float(v); break

        params = self.plant_parameters.get(esdl_id)
        if not params: return PlantDispatchOutput(0.0, 0.0, 250.0)

        bg_load_w = self._get_background_load_w(simulation_time)
        
        # Available headroom for the datacenter
        current_max_w = max(0.0, params["capacity_w"] - bg_load_w)
        current_min_w = params["min_load_w"] - bg_load_w
        
        actual_power_w = max(min(requested_power_w, current_max_w), current_min_w)
        delivered_power_w = actual_power_w * params["efficiency"]

        safe_limit_w = current_max_w * random.uniform(0.95, 1.0)
        ci_val = round(random.uniform(100.0, 500.0), 1)

        self.influx_connector.set_time_step_data_point(esdl_id, "Actual_Power_W", simulation_time, delivered_power_w)
        self.influx_connector.set_time_step_data_point(esdl_id, "Actual_Power_Limit_W", simulation_time, safe_limit_w)
        self.influx_connector.set_time_step_data_point(esdl_id, "Actual_Carbon_Intensity", simulation_time, ci_val)

        return PlantDispatchOutput(
            actual_power_w=delivered_power_w,
            actual_power_limit_ID=safe_limit_w,
            actual_carbon_intensity_ID=ci_val
        )
    
    def day_ahead_grid_driver(self, param_dict, simulation_time, time_step_number, esdl_id, energy_system):
        if simulation_time.tzinfo is None: simulation_time = simulation_time.replace(tzinfo=timezone.utc)
        start_hour = simulation_time.replace(minute=0, second=0, microsecond=0)

        p_lim, p_min, ci_plan = [], [], []
        params = self.plant_parameters.get(esdl_id)
        base_cap = params["capacity_w"] if params else 5_000_000.0

        for i in range(96): # 15-min steps for 24h
            t = start_hour + timedelta(minutes=15 * i)
            bg = self._get_background_load_w(t)
            
            limit_w = max(0.0, base_cap - bg)
            min_w = -base_cap
            ci = 250.0 + 150.0 * math.sin(i * 2 * math.pi / 96) # Sine wave CI for realism

            ts = t.isoformat()
            p_lim.append({"time": ts, "value": round(limit_w, 1)})
            p_min.append({"time": ts, "value": round(min_w, 1)})
            ci_plan.append({"time": ts, "value": round(ci, 1)})

        return DayAheadGridDriverOutput(
            power_limit_plan_DA=json.dumps(p_lim),
            mandated_min_power_draw_DA=json.dumps(p_min),
            carbon_intensity_plan_DA=json.dumps(ci_plan)
        )
    
if __name__ == "__main__":
    executor = Powerplantservice()
    try:
        executor.start_simulation()
    except Exception as e:
        LOGGER.error(f"Fatal: {e}")
        raise 
    finally:
        executor.stop_simulation()

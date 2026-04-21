import os
import json
import logging
from datetime import datetime, timedelta, timezone
from influxdb import InfluxDBClient

from esdl import esdl
import helics as h
from dots_infrastructure.DataClasses import EsdlId, TimeStepInformation
from dots_infrastructure.CalculationServiceHelperFunctions import get_single_param_with_name
from dots_infrastructure.Logger import LOGGER
from esdl import EnergySystem

from powerplantservice_base import PowerplantserviceBase
from powerplantservice_dataclasses import PlantDispatchOutput

class Powerplantservice(PowerplantserviceBase):

    def __init__(self):
        super().__init__()
        self.background_load_data = {}  # Stores { "YYYY-MM-DD HH:00:00+00:00" : load_value_in_MW }
        
        # Transformer limits in Megawatts (MW)
        self.transformer_limit_mw = 90.0 

    def init_calculation_service(self, energy_system: esdl.EnergySystem):
        super().init_calculation_service(energy_system)
        LOGGER.info("Initializing Transformer Grid Monitor states...")
        
        # 1. Connect to InfluxDB using K8s environment variables
        self.influx_host = os.environ.get('INFLUXDB_HOST', 'influxdb')
        self.influx_port = int(os.environ.get('INFLUXDB_PORT', 8086))
        self.influx_user = os.environ.get('INFLUXDB_USER', 'admin')
        self.influx_pass = os.environ.get('INFLUXDB_PASSWORD', 'admin')
        self.read_database = os.environ.get('INFLUXDB_NAME', 'GO-e')
        
        self.prefetch_transformer_data()

    def prefetch_transformer_data(self):
        """Fetches all transformer background load data from InfluxDB into memory."""
        LOGGER.info("Pre-fetching transformer background data from InfluxDB...")
        try:
            client = InfluxDBClient(
                host=self.influx_host, 
                port=self.influx_port, 
                username=self.influx_user, 
                password=self.influx_pass, 
                database=self.read_database
            )
            
            # Query the data you saved from the CSV
            query = f'SELECT "background_mva" FROM "transformer_background"'
            result = client.query(query)
            points = list(result.get_points(measurement='transformer_background'))
            
            for point in points:
                time_key = point['time']
                dt = datetime.strptime(time_key[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
                self.background_load_data[dt] = float(point['background_mva'])

            LOGGER.info(f"Successfully pre-fetched {len(self.background_load_data)} transformer data points.")
        except Exception as e:
            LOGGER.error(f"Failed to pre-fetch transformer data: {e}")

    def plant_dispatch(self, param_dict: dict, simulation_time: datetime, time_step_number: TimeStepInformation, esdl_id: EsdlId, energy_system: esdl.EnergySystem):
        
        # 1. Setup Time
        if simulation_time.tzinfo is None:
            simulation_time = simulation_time.replace(tzinfo=timezone.utc)
        current_hour = simulation_time.replace(minute=0, second=0, microsecond=0)
        
        # 2. Retrieve the requested power from the network balancer (in Watts)
        requested_power_w = get_single_param_with_name(param_dict, "grid_allocation_w")
        if requested_power_w is None:
            requested_power_w = 0.0

        # 3. Generate the 24-hour forecast
        day_ahead_signal = []
        for i in range(24):
            target_hour = current_hour + timedelta(hours=i)
            bg_load_mw = self.background_load_data.get(target_hour, 0.0)
            
            # Calculate constraints based on the +/- 90 MW limit
            max_allowed_mw = self.transformer_limit_mw - bg_load_mw
            min_required_mw = -self.transformer_limit_mw - bg_load_mw
            
            # Convert the limits to Watts for the HELICS payload
            day_ahead_signal.append({
                "hour_offset": i,
                "timestamp": target_hour.isoformat(),
                "background_load_w": round(bg_load_mw * 1000000.0, 2),
                "max_datacenter_load_w": round(max_allowed_mw * 1000000.0, 2),
                "min_datacenter_load_w": round(min_required_mw * 1000000.0, 2)
            })

        # 4. Apply Current Time Step Constraints
        # Grab hour 0's limits (which is exactly right now)
        current_max_w = day_ahead_signal[0]["max_datacenter_load_w"]
        current_min_w = day_ahead_signal[0]["min_datacenter_load_w"]
        
        # Clamp the requested power within the strict transformer limits
        actual_power_w = max(min(requested_power_w, current_max_w), current_min_w)

        # 5. Write to InfluxDB for dashboard monitoring
        self.influx_connector.set_time_step_data_point(esdl_id, "Actual_Power_W", simulation_time, actual_power_w)

        # 6. Output to Co-simulation
        return PlantDispatchOutput(
            actual_power_w=actual_power_w,
            day_ahead_signal_json=json.dumps(day_ahead_signal)
        )
    
    def day_ahead_grid_driver(self, param_dict : dict, simulation_time : datetime, time_step_number : TimeStepInformation, esdl_id : EsdlId, energy_system : EnergySystem):
        pass
    
if __name__ == "__main__":
    helics_simulation_executor = Powerplantservice()
    helics_simulation_executor.start_simulation()
    helics_simulation_executor.stop_simulation()
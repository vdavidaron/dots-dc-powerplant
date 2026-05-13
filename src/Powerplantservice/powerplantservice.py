from datetime import datetime, timedelta, timezone
import os
import json
import random
import logging
import math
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

def _extract_influxdb_profiles(asset):
    if not hasattr(asset, 'port'): return []
    profs = []
    for p in asset.port:
        if hasattr(p, 'profile'):
            for prof in p.profile:
                if prof.eClass.name == 'InfluxDBProfile':
                    profs.append(prof)
    return profs

def _parse_filters(filters_str):
    if not filters_str: return []
    parsed = []
    pairs = [p.strip() for p in filters_str.split(' AND ')]
    for pair in pairs:
        if '=' in pair:
            k, v = pair.split('=', 1)
            parsed.append({"tag": k.strip(), "value": v.strip().strip("'").strip('"')})
    return parsed

class Powerplantservice(PowerplantserviceBase):

    def __init__(self):
        super().__init__()
        self.background_load_data = {}  # { esdl_id: { dt : load_value_in_W } }
        self.carbon_intensity_data = {} # { esdl_id: { dt : gCO2eq/kWh } }
        self.price_data = {} # { esdl_id: { dt : price_in_EUR/MWh } }
        self.plant_parameters = {} 
        self.name_to_id = {}
        self.manual_subs = {}
        self._manual_subs_registered = False

    def init_calculation_service(self, energy_system: esdl.EnergySystem):
        super().init_calculation_service(energy_system)
        LOGGER.info("Initializing Transformer Grid Monitor (Realistic v2.1)...")
        
        # 1. PARSE ESDL
        for esdl_id in self.simulator_configuration.esdl_ids:
            # Default to 5MW if missing
            capacity_w = 5_000_000.0
            min_load_w = -5_000_000.0
            efficiency = 1.0
            asset_name = "Unknown Grid Connection"
            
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
                if getattr(esdl_plant, 'name', None):
                    asset_name = esdl_plant.name
                    
            profiles = _extract_influxdb_profiles(esdl_plant) if esdl_plant else []
            bg_prof = next((p for p in profiles if p.field == 'background_w'), None)
            carbon_prof = next((p for p in profiles if p.field == 'carbon_intensity'), None)
            price_prof = next((p for p in profiles if p.field == 'price'), None)
                    
            self.plant_parameters[esdl_id] = {
                "capacity_w": capacity_w,
                "min_load_w": min_load_w,
                "efficiency": efficiency,
                "name": asset_name,
                "bg_prof": self._parse_profile(bg_prof, asset_name, 'transformer_background', 'background_w'),
                "carbon_prof": self._parse_profile(carbon_prof, asset_name, 'carbon_intensity', 'carbon_intensity'),
                "price_prof": self._parse_profile(price_prof, asset_name, 'price', 'price')
            }
            self.background_load_data[esdl_id] = {}
            self.carbon_intensity_data[esdl_id] = {}
            self.price_data[esdl_id] = {}
            LOGGER.info(f"[ESDL] Grid {esdl_id} ('{asset_name}'): {capacity_w/1e6:.1f}MW cap, {min_load_w/1e6:.1f}MW min")
            if bg_prof: LOGGER.info(f"[ESDL Profile] '{asset_name}' (Background) -> host={self.plant_parameters[esdl_id]['bg_prof']['host']}")
            if carbon_prof: LOGGER.info(f"[ESDL Profile] '{asset_name}' (Carbon) -> host={self.plant_parameters[esdl_id]['carbon_prof']['host']}")
            if price_prof: LOGGER.info(f"[ESDL Profile] '{asset_name}' (Price) -> host={self.plant_parameters[esdl_id]['price_prof']['host']}")
        
        self._prefetch_data('bg_prof', self.background_load_data)
        self._prefetch_data('carbon_prof', self.carbon_intensity_data)
        self._prefetch_data('price_prof', self.price_data)
        
        if not any(self.background_load_data.values()):
            LOGGER.warning("No background load found. Using stochastic model.")
        if not any(self.carbon_intensity_data.values()):
            LOGGER.warning("No carbon intensity data found. Using fallback values.")
        if not any(self.price_data.values()):
            LOGGER.warning("No price data found. Using fallback values.")

    def _parse_profile(self, profile, default_name, default_meas, default_field):
        if profile:
            return {
                "host": os.environ.get('INFLUXDB_HOST') or profile.host or 'influxdb',
                "port": int(os.environ.get('INFLUXDB_PORT') or profile.port or 8086),
                "db": os.environ.get('INFLUXDB_NAME') or profile.database or 'GO-e',
                "measurement": profile.measurement,
                "field": profile.field,
                "multiplier": float(profile.multiplier) if profile.multiplier is not None else 1.0,
                "filters": _parse_filters(profile.filters)
            }
        else:
            return {
                "host": os.environ.get('INFLUXDB_HOST', 'influxdb'),
                "port": int(os.environ.get('INFLUXDB_PORT', 8086)),
                "db": os.environ.get('INFLUXDB_NAME', 'GO-e'),
                "measurement": default_meas,
                "field": default_field,
                "multiplier": 1.0,
                "filters": [{"tag": "name", "value": default_name}]
            }

    def _prefetch_data(self, profile_key, data_dict):
        start = self.simulator_configuration.start_time
        if start.tzinfo is None: start = start.replace(tzinfo=timezone.utc)
        stop = start + timedelta(seconds=self.simulator_configuration.simulation_duration_in_seconds + 86400)
        start_str = start.strftime('%Y-%m-%dT%H:%M:%SZ')
        stop_str  = stop.strftime('%Y-%m-%dT%H:%M:%SZ')

        clients = {}
        for esdl_id, props in self.plant_parameters.items():
            prof = props[profile_key]
            conn_key = (prof['host'], prof['port'], prof['db'])
            if conn_key not in clients:
                try:
                    clients[conn_key] = InfluxDBClient(
                        host=prof['host'], port=prof['port'],
                        username=os.environ.get('INFLUXDB_USER', 'admin'),
                        password=os.environ.get('INFLUXDB_PASSWORD', 'admin'),
                        database=prof['db']
                    )
                except Exception as e:
                    LOGGER.warning(f"Could not create InfluxDB client for {conn_key}: {e}")
                    continue
            
            client = clients[conn_key]
            where_parts = [f"time >= '{start_str}'", f"time <= '{stop_str}'"]
            for f in prof['filters']:
                where_parts.append(f"\"{f['tag']}\"='{f['value']}'")
            where_clause = " AND ".join(where_parts)

            query = f'SELECT "{prof["field"]}" FROM "{prof["measurement"]}" WHERE {where_clause}'
            try:
                result = client.query(query)
                points_found = 0
                for point in result.get_points():
                    raw_val = point.get(prof['field'])
                    if raw_val is None: continue
                    dt = datetime.fromisoformat(point['time'].replace('Z', '+00:00'))
                    data_dict[esdl_id][dt] = float(raw_val) * prof['multiplier']
                    points_found += 1
                LOGGER.info(f"Pre-fetched {points_found} {profile_key} points for {esdl_id}.")
            except Exception as e:
                LOGGER.warning(f"InfluxDB pre-fetch failed for {esdl_id} ({profile_key}): {e}")

    def _get_background_load_w(self, t, esdl_id):
        if t.tzinfo is None: t = t.replace(tzinfo=timezone.utc)
        hour_key = t.replace(minute=0, second=0, microsecond=0)
        
        asset_data = self.background_load_data.get(esdl_id, {})
        if hour_key in asset_data:
            return asset_data[hour_key]
        
        # Deterministic fallback: Assume transformer is loaded on average
        # Peak load in evening (around 18:00-20:00)
        hour = t.hour + t.minute / 60.0
        profile = 1.0 + 0.2 * math.sin(math.pi * (hour - 8.0) / 12.0)
        
        rng = random.Random(int(hour_key.timestamp()))
        daily_noise = rng.uniform(-0.1, 0.1)
        
        return 1_500_000.0 * profile * (1.0 + daily_noise)

    def _get_carbon_intensity_val(self, t, esdl_id):
        if t.tzinfo is None: t = t.replace(tzinfo=timezone.utc)
        # Match against exact 15-min entries or floor to nearest 15
        key = t.replace(second=0, microsecond=0)
        
        asset_data = self.carbon_intensity_data.get(esdl_id, {})
        if key in asset_data:
            return asset_data[key]
        
        # Fallback if specific minute not found: check hourly key
        hour_key = key.replace(minute=0)
        if hour_key in asset_data:
            return asset_data[hour_key]

        # Deterministic fallback: Smooth daily curve
        # High CI at night, low CI at noon (solar effect)
        hour = t.hour + t.minute / 60.0
        return 250.0 + 100.0 * math.sin(math.pi * (hour + 6.0) / 12.0)

    def _get_price_val(self, t, esdl_id):
        if t.tzinfo is None: t = t.replace(tzinfo=timezone.utc)
        # Match against exact 15-min entries or floor to nearest 15
        key = t.replace(second=0, microsecond=0)
        
        asset_data = self.price_data.get(esdl_id, {})
        if key in asset_data:
            return asset_data[key]
        
        # Fallback if specific minute not found: check hourly key
        hour_key = key.replace(minute=0)
        if hour_key in asset_data:
            return asset_data[hour_key]

        # Deterministic fallback: Smooth daily curve
        # High CI at night, low CI at noon (solar effect)
        hour = t.hour + t.minute / 60.0
        return 50.0 + 30.0 * math.sin(math.pi * (hour - 8.0) / 12.0)

    def plant_state(self, param_dict: dict, simulation_time: datetime, time_step_number: TimeStepInformation, esdl_id: EsdlId, energy_system: esdl.EnergySystem):
        params = self.plant_parameters.get(esdl_id)
        if not params: return PlantDispatchOutput(0.0, 0.0, 250.0, 0.0)

        bg_load_w = self._get_background_load_w(simulation_time, esdl_id)
        
        # Available headroom for the datacenter (max import)
        current_max_w = max(0.0, params["capacity_w"] - bg_load_w)

        # Mandate: positive = grid surplus the microgrid MUST absorb
        #          negative = normal minimum offtake obligation
        # Formula: min_load_w is the minimum grid import (can be negative = grid can export)
        # When bg_load_w is negative (upstream renewables pushing in), min_w rises above zero.
        current_min_w = params["min_load_w"] - bg_load_w
        
        safe_limit_w = current_max_w 
        ci_val = self._get_carbon_intensity_val(simulation_time, esdl_id)

        # Store actual power for the next cycle (plant_dispatch runs same step)
        actual_power_w = getattr(self, "last_actual_power_w", {}).get(esdl_id, 0.0)
        price = self._get_price_val(simulation_time, esdl_id)

        self.influx_connector.set_time_step_data_point(esdl_id, "Mandated_Min_Power_W", simulation_time, current_min_w)
        self.influx_connector.set_time_step_data_point(esdl_id, "Actual_Price_ID", simulation_time, price)

        return PlantDispatchOutput(
            actual_power_w=actual_power_w,
            actual_power_limit_ID=safe_limit_w,
            actual_carbon_intensity_ID=ci_val,
            mandated_min_power_draw_ID=current_min_w,
            actual_electricity_price_ID=price,
        )

    def plant_dispatch(self, param_dict: dict, simulation_time: datetime, time_step_number: TimeStepInformation, esdl_id: EsdlId, energy_system: esdl.EnergySystem):
        requested_power_w = get_single_param_with_name(param_dict, "grid_allocation_w")
        if requested_power_w is None:
            requested_power_w = 0.0
        else:
            requested_power_w = float(requested_power_w)

        params = self.plant_parameters.get(esdl_id)
        if not params: return {}

        bg_load_w = self._get_background_load_w(simulation_time, esdl_id)
        
        # Available headroom for the datacenter
        current_max_w = max(0.0, params["capacity_w"] - bg_load_w)
        current_min_w = params["min_load_w"] - bg_load_w
        
        actual_power_w = max(min(requested_power_w, current_max_w), current_min_w)
        delivered_power_w = actual_power_w * params["efficiency"]

        safe_limit_w = current_max_w 
        ci_val = self._get_carbon_intensity_val(simulation_time, esdl_id)
        price = self._get_price_val(simulation_time, esdl_id)

        if not hasattr(self, "last_actual_power_w"):
            self.last_actual_power_w = {}
        self.last_actual_power_w[esdl_id] = delivered_power_w

        self.influx_connector.set_time_step_data_point(esdl_id, "Actual_Power_W", simulation_time, delivered_power_w)
        self.influx_connector.set_time_step_data_point(esdl_id, "Actual_Power_Limit_W", simulation_time, safe_limit_w)
        self.influx_connector.set_time_step_data_point(esdl_id, "Actual_Carbon_Intensity", simulation_time, ci_val)
        self.influx_connector.set_time_step_data_point(esdl_id, "Actual_Price_EUR_per_MWh", simulation_time, price)
        self.influx_connector.set_time_step_data_point(esdl_id, "Mandated_Min_Power_W", simulation_time, current_min_w)

        # Cumulative grid-side counters (this plant's contribution only)
        if not hasattr(self, "_cum"):
            self._cum = {}
        cum = self._cum.setdefault(esdl_id, {"energy_kwh": 0.0, "carbon_g": 0.0, "cost_eur": 0.0})
        dt_h = 900.0 / 3600.0  # 15-min step
        step_energy_kwh = (delivered_power_w / 1000.0) * dt_h  # signed (negative when soaking up)
        cum["energy_kwh"] += step_energy_kwh
        # Carbon and cost only apply to positive (imported) energy
        if step_energy_kwh > 0:
            cum["carbon_g"] += ci_val * step_energy_kwh
            cum["cost_eur"] += price * step_energy_kwh / 1000.0  # price[EUR/MWh] × kWh / 1000
        self.influx_connector.set_time_step_data_point(esdl_id, "Cumulative_Grid_Energy_kWh", simulation_time, cum["energy_kwh"])
        self.influx_connector.set_time_step_data_point(esdl_id, "Cumulative_Grid_Carbon_g",  simulation_time, cum["carbon_g"])
        self.influx_connector.set_time_step_data_point(esdl_id, "Cumulative_Grid_Cost_EUR",  simulation_time, cum["cost_eur"])

        return {}
    
    def day_ahead_grid_driver(self, param_dict, simulation_time, time_step_number, esdl_id, energy_system):
        if simulation_time.tzinfo is None: simulation_time = simulation_time.replace(tzinfo=timezone.utc)
        start_hour = simulation_time.replace(minute=0, second=0, microsecond=0)

        p_lim, p_min, ci_plan, price_plan = [], [], [], []
        params = self.plant_parameters.get(esdl_id)
        base_cap = params["capacity_w"] if params else 5_000_000.0
        base_min = params["min_load_w"] if params else -5_000_000.0

        for i in range(96): # 15-min steps for 24h
            t = start_hour + timedelta(minutes=15 * i)
            bg = self._get_background_load_w(t, esdl_id)
            
            limit_w = max(0.0, base_cap - bg)
            min_w = base_min - bg
            ci = self._get_carbon_intensity_val(t, esdl_id)
            price = self._get_price_val(t, esdl_id)

            p_lim.append(round(limit_w, 1))
            p_min.append(round(min_w, 1))
            ci_plan.append(round(ci, 1))
            price_plan.append(round(price, 1))

        # Log plan signals to InfluxDB for monitoring
        self.influx_connector.set_time_step_data_point(esdl_id, "power_limit_plan_DA", simulation_time, json.dumps(p_lim))
        self.influx_connector.set_time_step_data_point(esdl_id, "mandated_min_power_draw_DA", simulation_time, json.dumps(p_min))
        self.influx_connector.set_time_step_data_point(esdl_id, "carbon_intensity_plan_DA", simulation_time, json.dumps(ci_plan))
        self.influx_connector.set_time_step_data_point(esdl_id, "electricity_price_plan_DA", simulation_time, json.dumps(price_plan))

        return DayAheadGridDriverOutput(
            power_limit_plan_DA=p_lim,
            mandated_min_power_draw_DA=p_min,
            carbon_intensity_plan_DA=ci_plan,
            electricity_price_plan_DA=price_plan,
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

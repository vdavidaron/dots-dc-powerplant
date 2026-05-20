import unittest
import helics as h
import json
from datetime import datetime, timezone, timedelta
from dots_infrastructure.DataClasses import SimulatorConfiguration, TimeStepInformation
from esdl.esdl_handler import EnergySystemHandler
from dots_infrastructure import CalculationServiceHelperFunctions
import sys
import os
from unittest.mock import MagicMock

current_dir = os.path.dirname(__file__)
src_path = os.path.abspath(os.path.join(current_dir, '..', 'src', 'Powerplantservice'))
sys.path.append(src_path)

# -----------------------------------------------------------------------------
# 1. Attempt to import your actual service. 
# -----------------------------------------------------------------------------
try:
    from powerplantservice import Powerplantservice
except ImportError as e:
    print(f"❌ Failed to import service: {e}")
    Powerplantservice = None

# -----------------------------------------------------------------------------
# 2. Test Configuration
# -----------------------------------------------------------------------------
BROKER_TEST_PORT = 23405
# Making it timezone-aware.
START_DATE_TIME = datetime(2023, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
SIMULATION_DURATION_IN_SECONDS = 86400 * 7 # 7 days

# IMPORTANT: Match your ESDL file!
TEST_ESDL_ID = "7846574e-ebe5-4d68-ae86-e4cb816eb250" 

def mock_simulator_environment():
    """Mocks the exact payload the DOTS orchestrator sends via environment variables."""
    return SimulatorConfiguration(
        "PowerPlantService",                 # name
        [TEST_ESDL_ID],                      # esdl_ids
        "Mock-Transformer-Federate",         # federate_name
        "127.0.0.1",                         # broker_ip
        BROKER_TEST_PORT,                    # broker_port
        "local-test-sim",                    # simulation_id
        SIMULATION_DURATION_IN_SECONDS,      # simulation_duration
        START_DATE_TIME,                     # calculation_start_datetime
        "localhost",                         # influxdb_host
        "8086",                              # influxdb_port
        "admin",                             # influxdb_username
        "admin",                             # influxdb_password
        "GO-e",                              # influxdb_database_name
        h.HelicsLogLevel.DEBUG,              # log_level
        ["PowerPlant"]                       # registered_esdl_classes
    )

class TestPowerPlantService(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        """Runs once before all tests: Spins up a local HELICS broker."""
        init_string = f"-f 1 --name=mainbroker --port={BROKER_TEST_PORT}"
        cls.broker = h.helicsCreateBroker("zmq", "", init_string)
        assert h.helicsBrokerIsConnected(cls.broker), "Failed to start local test broker!"

    @classmethod
    def tearDownClass(cls):
        """Runs once after all tests: Safely shuts down the HELICS broker."""
        h.helicsBrokerDisconnect(cls.broker)
        h.helicsBrokerFree(cls.broker)
        h.helicsCloseLibrary()

    def setUp(self):
        """Runs before each individual test."""
        if Powerplantservice is None:
            self.fail("PowerPlantService could not be imported. Fix your import statements first!")

        # Load your actual ESDL file first to get IDs
        self.esh = EnergySystemHandler()
        try:
            # Look for the ESDL file in the simulation directory
            esdl_path = os.path.abspath(os.path.join(current_dir, '..', '..', 'dots-simulation', 'datacenter_bess_scenario.esdl'))
            self.esh.load_file(esdl_path) 
            self.energy_system = self.esh.get_energy_system()
        except Exception as e:
            self.fail(f"Could not load ESDL file from {esdl_path}: {e}")

        # Dynamically find all PowerPlant IDs
        from esdl import esdl as esdl_types
        plants = [obj.id for obj in self.energy_system.eAllContents() if isinstance(obj, esdl_types.PowerPlant)]
        if not plants:
            self.fail("No PowerPlant assets found in the test ESDL!")
        self.test_esdl_id = plants[0]

        # Inject the mock configuration with dynamic IDs
        def dynamic_mock_config():
            return SimulatorConfiguration(
                "PowerPlantService",                 # name
                plants,                              # esdl_ids
                "Mock-Transformer-Federate",         # federate_name
                "127.0.0.1",                         # broker_ip
                BROKER_TEST_PORT,                    # broker_port
                "local-test-sim",                    # simulation_id
                SIMULATION_DURATION_IN_SECONDS,      # simulation_duration
                START_DATE_TIME,                     # calculation_start_datetime
                "localhost",                         # influxdb_host
                "8086",                              # influxdb_port
                "admin",                             # influxdb_username
                "admin",                             # influxdb_password
                "GO-e",                              # influxdb_database_name
                h.HelicsLogLevel.DEBUG,              # log_level
                ["PowerPlant"]                       # registered_esdl_classes
            )
        CalculationServiceHelperFunctions.get_simulator_configuration_from_environment = dynamic_mock_config

        # K8s Env Vars for InfluxDB
        os.environ['INFLUXDB_HOST'] = 'localhost'
        os.environ['INFLUXDB_PORT'] = '8086'
        os.environ['INFLUXDB_USER'] = 'admin'
        os.environ['INFLUXDB_PASSWORD'] = 'admin'
        os.environ['INFLUXDB_NAME'] = 'GO-e'

        self.service = Powerplantservice()
        
    def test_1_service_instantiation(self):
        """Tests if the service can initialize and connect to HELICS."""
        self.assertIsNotNone(self.service, "Service instantiated but returned None")
        print("\n✅ Service instantiated successfully!")

    def test_2_prefetch_logic(self):
        """Tests if the database read attempts to execute without crashing."""
        self.service.init_calculation_service(self.energy_system)
        
        self.assertIsInstance(self.service.background_load_data, dict)
        # Now it's a dict of dicts, so we check if the asset entry exists
        self.assertIn(self.test_esdl_id, self.service.background_load_data)
        print(f"\n✅ Pre-fetch executed. Initialized storage for {len(self.service.background_load_data)} assets.")

    def test_3_physical_clamping_limits(self):
        """Verifies that the requested grid allocation is strictly clamped to transformer limits."""
        self.service.init_calculation_service(self.energy_system)
        
        # Mock the DB writer
        self.service.influx_connector.set_time_step_data_point = MagicMock()
        mock_time_step = MagicMock()

        test_time = START_DATE_TIME
        current_hour = test_time.replace(minute=0, second=0, microsecond=0)
        
        # INJECT FAKE DATA FOR EXACT MATH VERIFICATION
        # ESDL says 75 MW capacity.
        # Let's say background load is currently 25 MW.
        # Updated to use nested dictionary [esdl_id][timestamp]
        self.service.background_load_data[self.test_esdl_id][current_hour] = 25_000_000.0
        
        # Available Headroom = 75 - 25 = 50 MW
        # Min limit = -75 - 25 = -100 MW

        # Scenario A: Requesting 10 MW -> OK
        output = self.service.plant_dispatch(
            param_dict={"grid_allocation_w": 10_000_000.0},
            simulation_time=test_time,
            time_step_number=mock_time_step,
            esdl_id=self.test_esdl_id,
            energy_system=self.energy_system
        )
        print(f"Actual power: {output.actual_power_w}")
        self.assertEqual(output.actual_power_w, 10_000_000.0)

        # Scenario B: Requesting 80 MW -> Should clamp to 50 MW
        output = self.service.plant_dispatch(
            param_dict={"grid_allocation_w": 80_000_000.0},
            simulation_time=test_time,
            time_step_number=mock_time_step,
            esdl_id=self.test_esdl_id,
            energy_system=self.energy_system
        )
        print(f"Actual power: {output.actual_power_w}")
        self.assertEqual(output.actual_power_w, 50_000_000.0)

        # Scenario C: Requesting -150 MW -> Should clamp to -100 MW
        output = self.service.plant_dispatch(
            param_dict={"grid_allocation_w": -150_000_000.0},
            simulation_time=test_time,
            time_step_number=mock_time_step,
            esdl_id=self.test_esdl_id,
            energy_system=self.energy_system
        )
        print(f"Actual power: {output.actual_power_w}")
        self.assertEqual(output.actual_power_w, -100_000_000.0)
        print("\n✅ Transformer strict clipping limits are mathematically verified!")

    def test_4_day_ahead_grid_driver(self):
        """Verifies the Day-Ahead JSON generation."""
        self.service.init_calculation_service(self.energy_system)
        
        # Mock the DB writer to avoid attribute errors in tests
        self.service.influx_connector.set_time_step_data_point = MagicMock()
        mock_time_step = MagicMock()

        test_time = START_DATE_TIME
        out = self.service.day_ahead_grid_driver(
            param_dict={}, simulation_time=test_time, 
            time_step_number=mock_time_step, esdl_id=self.test_esdl_id, energy_system=self.energy_system
        )
        
        self.assertNotEqual(out.power_limit_plan_DA, "", "DA Power limit plan should NOT be empty")
        
        # Verify JSON payload is an array of 96 intervals (15-min steps for 24h)
        p_lim = json.loads(out.power_limit_plan_DA)
        self.assertIsInstance(p_lim, list)
        self.assertEqual(len(p_lim), 96, "Day ahead signal must contain 96 intervals")
        
        ci_plan = json.loads(out.carbon_intensity_plan_DA)
        self.assertEqual(len(ci_plan), 96)
        
        print("\n✅ Day-ahead grid driver generates 96-step forecasts correctly!")

if __name__ == '__main__':
    unittest.main(failfast=False)
if __name__ == '__main__':
    unittest.main(failfast=False)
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
# Making it timezone-aware. We start slightly before noon to test the 12:00 trigger.
START_DATE_TIME = datetime(2024, 1, 25, 11, 45, 0, tzinfo=timezone.utc)
SIMULATION_DURATION_IN_SECONDS = 3600 # 1 hour

# IMPORTANT: Ensure this matches your ESDL file!
TEST_ESDL_ID = "b3640e4a-4465-42b4-84bd-b28db8356477" 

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

        # Inject the mock configuration
        CalculationServiceHelperFunctions.get_simulator_configuration_from_environment = mock_simulator_environment

        # Load your actual ESDL file (Update this name if your file is named differently)
        self.esh = EnergySystemHandler()
        try:
            self.esh.load_file("datacenter_bess_scenario.esdl") 
            self.energy_system = self.esh.get_energy_system()
        except Exception as e:
            self.fail(f"Could not load ESDL file: {e}")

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
        # Initialize (which triggers prefetch_transformer_data)
        self.service.init_calculation_service(self.energy_system)
        
        # We don't strictly assert the length here in case your local DB is empty,
        # but we check that the dictionary was created.
        self.assertIsInstance(self.service.background_load_data, dict)
        print(f"\n✅ Pre-fetch executed. Loaded {len(self.service.background_load_data)} points from DB.")

    def test_3_physical_clamping_limits(self):
        """Verifies that the requested grid allocation is strictly clamped to transformer limits."""
        self.service.init_calculation_service(self.energy_system)
        
        # Mock the DB writer
        self.service.influx_connector.set_time_step_data_point = MagicMock()
        mock_time_step = MagicMock()

        test_time = START_DATE_TIME
        current_hour = test_time.replace(minute=0, second=0, microsecond=0)
        
        # INJECT FAKE DATA FOR EXACT MATH VERIFICATION
        # Let's say background load is currently 40 MW.
        self.service.background_load_data[current_hour] = 40.0
        
        # Max limit should be: 90 - 40 = 50 MW (50,000,000 W)
        # Min limit should be: -90 - 40 = -130 MW (-130,000,000 W)

        # Scenario A: Requesting exactly within bounds (10 MW) -> Should return 10 MW
        output = self.service.plant_dispatch(
            param_dict={"grid_allocation_w": 10000000.0},
            simulation_time=test_time,
            time_step_number=mock_time_step,
            esdl_id=TEST_ESDL_ID,
            energy_system=self.energy_system
        )
        self.assertEqual(output.actual_power_w, 10000000.0)

        # Scenario B: Requesting TOO MUCH positive load (80 MW) -> Should clamp to 50 MW
        output = self.service.plant_dispatch(
            param_dict={"grid_allocation_w": 80000000.0},
            simulation_time=test_time,
            time_step_number=mock_time_step,
            esdl_id=TEST_ESDL_ID,
            energy_system=self.energy_system
        )
        self.assertEqual(output.actual_power_w, 50000000.0)

        # Scenario C: Requesting TOO MUCH negative load (-150 MW) -> Should clamp to -130 MW
        output = self.service.plant_dispatch(
            param_dict={"grid_allocation_w": -150000000.0},
            simulation_time=test_time,
            time_step_number=mock_time_step,
            esdl_id=TEST_ESDL_ID,
            energy_system=self.energy_system
        )
        self.assertEqual(output.actual_power_w, -130000000.0)
        print("\n✅ Transformer strict clipping limits are mathematically verified!")

    def test_4_day_ahead_signal_trigger(self):
        """Verifies the Day-Ahead JSON is ONLY generated at 12:00 PM."""
        self.service.init_calculation_service(self.energy_system)
        self.service.influx_connector.set_time_step_data_point = MagicMock()
        mock_time_step = MagicMock()

        # 1. Test 11:45 AM (Should return empty string)
        time_1145 = datetime(2024, 1, 25, 11, 45, 0, tzinfo=timezone.utc)
        out_1145 = self.service.plant_dispatch(
            param_dict={"grid_allocation_w": 0.0}, simulation_time=time_1145, 
            time_step_number=mock_time_step, esdl_id=TEST_ESDL_ID, energy_system=self.energy_system
        )
        print(f"Day-ahead signal at 11:45: '{out_1145.day_ahead_signal_json}'")
        self.assertEqual(out_1145.day_ahead_signal_json, "", "Signal should be empty at 11:45")

        # 2. Test 12:00 PM (Should generate JSON)
        time_1200 = datetime(2024, 1, 25, 12, 0, 0, tzinfo=timezone.utc)
        out_1200 = self.service.plant_dispatch(
            param_dict={"grid_allocation_w": 0.0}, simulation_time=time_1200, 
            time_step_number=mock_time_step, esdl_id=TEST_ESDL_ID, energy_system=self.energy_system
        )
        self.assertNotEqual(out_1200.day_ahead_signal_json, "", "Signal should NOT be empty at 12:00")
        
        # Verify JSON payload is an array of 24 hours
        parsed_json = json.loads(out_1200.day_ahead_signal_json)
        self.assertIsInstance(parsed_json, list)
        self.assertEqual(len(parsed_json), 24, "Day ahead signal must contain exactly 24 hours")
        
        # 3. Test 12:15 PM (Should return empty string again)
        time_1215 = datetime(2024, 1, 25, 12, 15, 0, tzinfo=timezone.utc)
        out_1215 = self.service.plant_dispatch(
            param_dict={"grid_allocation_w": 0.0}, simulation_time=time_1215, 
            time_step_number=mock_time_step, esdl_id=TEST_ESDL_ID, energy_system=self.energy_system
        )
        self.assertEqual(out_1215.day_ahead_signal_json, "", "Signal should be empty at 12:15")
        
        print("\n✅ Day-ahead signal trigger fires exactly at 12:00 with a 24-hour payload!")

if __name__ == '__main__':
    unittest.main(failfast=False)
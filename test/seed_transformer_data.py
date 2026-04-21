import os
import csv
from datetime import datetime, timedelta, timezone
from influxdb import InfluxDBClient

# --- 1. SETUP INFLUXDB CONNECTION ---
# Uses your Kubernetes environment variables, falling back to localhost for local testing
influx_host = os.environ.get('INFLUXDB_HOST', 'localhost')
influx_port = int(os.environ.get('INFLUXDB_PORT', 8086))
influx_user = os.environ.get('INFLUXDB_USER', 'admin')
influx_pass = os.environ.get('INFLUXDB_PASSWORD', 'admin')
database_name = os.environ.get('INFLUXDB_NAME', 'GO-e')

print(f"Connecting to InfluxDB at {influx_host}:{influx_port}...")
client = InfluxDBClient(
    host=influx_host, 
    port=influx_port, 
    username=influx_user, 
    password=influx_pass, 
    database=database_name
)

# Ensure the database exists
client.create_database(database_name)

# --- 2. CONFIGURATION ---
csv_file_path = "HSMS_station.csv"
target_year_column = "Jaar1"
measurement_name = "transformer_background"

# InfluxDB requires actual dates. We map hour 0 to Jan 1st of your simulation year.
# Adjust the year (2024) if your simulation runs in a different year.
simulation_start_date = datetime(2023, 1, 1, 0, 0, 0, tzinfo=timezone.utc)

data_points = []

# --- 3. PARSE CSV AND FORMAT POINTS ---
print(f"Reading hourly data from {csv_file_path}...")

try:
    with open(csv_file_path, mode='r', encoding='utf-8') as file:
        # Assuming tab-separated based on your snippet. If it uses semicolons, change delimiter to ';'
        reader = csv.DictReader(file, delimiter=';')
        
        # Keep track of the hour index to calculate the date
        hour_index = 0 
        
        for row in reader:
            # 1. Grab the specific year and convert European decimal comma to a dot
            raw_value = row[target_year_column]
            clean_value = float(raw_value.replace(',', '.'))
            
            # 2. Calculate the exact timestamp for this hour
            current_time = simulation_start_date + timedelta(hours=hour_index)
            utc_time_string = current_time.strftime('%Y-%m-%dT%H:%M:%SZ')

            # 3. Build the InfluxDB JSON point
            point = {
                "measurement": measurement_name,
                "time": utc_time_string,
                "fields": {
                    "background_mva": clean_value
                }
            }
            data_points.append(point)
            hour_index += 1

    # --- 4. WRITE TO DATABASE IN BATCHES ---
    print(f"Prepared {len(data_points)} hourly points. Writing to InfluxDB...")
    
    # Write in batches of 1000 to avoid overloading the database memory
    client.write_points(data_points, batch_size=1000)
    print("✅ Successfully saved all transformer background data to InfluxDB!")

except FileNotFoundError:
    print(f"❌ Error: Could not find the file '{csv_file_path}'. Make sure it is in the same directory.")
except KeyError as e:
    print(f"❌ Error: Could not find column {e} in your CSV. Check your delimiter (tabs vs commas) and headers.")
except Exception as e:
    print(f"❌ An unexpected error occurred: {e}")
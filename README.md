# Power Plant (Grid Connection) Calculation Service

A DOTS-helics calculation service that simulates an external grid connection, managing background transformer load, spot price fluctuations, carbon intensity variation, and grid absorption mandates.

## Table of Contents
- [Overview](#overview)
- [ESDL Asset Mapping](#esdl-asset-mapping)
- [Calculations & HELICS Federation](#calculations--helics-federation)
- [Min-Load Surplus Mandates](#min-load-surplus-mandates)
- [Data Config & InfluxDB Prefetching](#data-config--influxdb-prefetching)
- [Deterministic Fallback Models](#deterministic-fallback-models)
- [Project Structure](#project-structure)
- [How to Build & Run](#how-to-build--run)

---

## Overview

The **Power Plant Service** models the physical interface between the local datacenter microgrid and the national distribution network (transformer connection). It calculates real-time capacity headroom by subtracting background grid loads, tracks spot EPEX electricity pricing, and publishes grid carbon footprints. It also enforces min-load surplus mandates when upstream renewable overproduction occurs.

The service logic is implemented in [powerplantservice.py](src/Powerplantservice/powerplantservice.py) and inherits from the generated [PowerplantserviceBase](src/Powerplantservice/powerplantservice_base.py) class.

---

## ESDL Asset Mapping

During simulation initialization (in `init_calculation_service`), the service parses the incoming Energy System Description Language (ESDL) topology to configure its grid properties:

- **ESDL Asset Type:** `PowerPlant`
- **Properties Handled:**
  - `power`: Maximum grid capacity in Watts. Defaults to `5_000_000.0` W (5 MW).
  - `minLoad`: Minimum grid loading (feed-in floor) in Watts. Negative values represent export capabilities. Defaults to `-power` if missing.
  - `efficiency`: Transformer efficiency factor (0.0 to 1.0). Defaults to `1.0`.
  - `name`: Friendly name of the grid connection.
- **Min-Load Mandate KPI:** Queries the `ElectricityNetwork` asset's KPI list to check the `enable_mandate` flag. If set to `False`, the min-load floor is set to zero (disabling surplus absorption requirements).

---

## Calculations & HELICS Federation

The service defines three core calculations configured in [input.json](input.json):

### 1. `plant_state`
- **Execution Interval:** 900 seconds (15 minutes) | **Offset:** 0 seconds
- **Purpose:** Publishes grid parameters and headroom limits to the EMS.
- **HELICS Outputs:**
  - `actual_power_w` (Unit: `W`, Type: `DOUBLE`): Power supplied/absorbed in the previous step.
  - `actual_power_limit_ID` (Unit: `W`, Type: `DOUBLE`): Maximum headroom available for import ($\text{capacity} - \text{background load}$).
  - `actual_carbon_intensity_ID` (Unit: `gCO2/kWh`, Type: `DOUBLE`): Carbon intensity of grid import.
  - `actual_electricity_price_ID` (Unit: `EUR/MWh`, Type: `DOUBLE`): Electricity spot price.
  - `mandated_min_power_draw_ID` (Unit: `W`, Type: `DOUBLE`): Minimum import draw required.

### 2. `plant_dispatch`
- **Execution Interval:** 900 seconds (15 minutes) | **Offset:** 20 seconds
- **Purpose:** Receives grid routing setpoints from the balancer and updates the physical transformer state.
- **HELICS Inputs:**
  - `grid_allocation_w` (Unit: `W`, Type: `DOUBLE`, Published by `ElectricityNetwork`): Target grid import command.
- **Logic:** Clamps the requested setpoint between the real-time min-load limit and max-load headroom, applies efficiency losses, and stores the resulting value to publish in the next step.

### 3. `day_ahead_grid_driver`
- **Execution Interval:** 43200 seconds (12 hours) | **Offset:** 1 second
- **Purpose:** Outputs 24-hour day-ahead grid forecast vectors (96 steps) for the optimizer LP.
- **HELICS Outputs:**
  - `power_limit_plan_DA`, `mandated_min_power_draw_DA`, `carbon_intensity_plan_DA`, `electricity_price_plan_DA` (Unit: `VECTOR`, Type: `VECTOR`).

---

## Min-Load Surplus Mandates

The minimum power limit is calculated as:
$$\text{Min Limit} = \text{minLoad} - \text{background load}$$
- If the background load becomes negative (upstream solar surplus), the minimum limit rises above zero, indicating a **mandated grid surplus** that the local microgrid must absorb.
- **Global Override:** If the `enable_mandate` ESDL KPI is set to `False`, the min-load floor is forced to zero:
  $$\text{Min Limit} = \min(0.0, \text{Min Limit})$$

---

## Data Config & InfluxDB Prefetching

The service queries ESDL `InfluxDBProfile` configurations to prefetch three metrics during startup:
- **Background Load Profile:** Measurement `transformer_background`, field `background_w`.
- **Carbon Intensity Profile:** Measurement `carbon_intensity`, field `carbon_intensity`.
- **Spot Price Profile:** Measurement `price`, field `price`.

All metrics are prefetched and cached in memory at startup. Periodic writes are buffered and flushed once every 96 steps (1 simulated day).

---

## Deterministic Fallback Models

If InfluxDB queries return no values, the service falls back to diurnal sinusoidal curves:
- **Background Load (W):**
  $$\text{Load} = 1.5 \times 10^6 \times \left(1.0 + 0.2 \sin\left(\pi \times \frac{\text{Hour} - 8}{12}\right)\right)$$
- **Carbon Intensity ($gCO_2/kWh$):**
  $$\text{CI} = 250.0 + 100.0 \sin\left(\pi \times \frac{\text{Hour} + 6}{12}\right)$$
- **Electricity Price (EUR/MWh):**
  $$\text{Price} = 50.0 + 30.0 \sin\left(\pi \times \frac{\text{Hour} - 8}{12}\right)$$

---

## Project Structure

- [pyproject.toml](pyproject.toml): Package configuration and dependency list.
- [Dockerfile](Dockerfile): Container build utilizing `python:3.13-slim`.
- [code_gen.py](code_gen.py): Code generator invocation script to rebuild base classes.
- [input.json](input.json): Federation calculation specifications.
- **src/Powerplantservice/**
  - [powerplantservice.py](src/Powerplantservice/powerplantservice.py): Primary logic overrides.
  - [powerplantservice_base.py](src/Powerplantservice/powerplantservice_base.py): Base class handling HELICS boilerplate.
  - [powerplantservice_dataclasses.py](src/Powerplantservice/powerplantservice_dataclasses.py): Return types for service calculations.

---

## How to Build & Run

### Local Execution
```bash
python src/Powerplantservice/powerplantservice.py
```

### Docker Build
```bash
docker build -t power-plant-service:latest .
```

---

## Thesis modifications (MSc)

- **Configurable noise seed.** The synthetic transformer-background fallback (used only when a real sample is missing) now mixes a `sim_seed` ESDL KPI into its RNG, so multi-seed Monte-Carlo runs produce independent realisations. The grid import limit remains `capacity - background load`; curtailment severity is set by the connection capacity (`PowerPlant.power`), which the thesis grid-limit sweep varies.

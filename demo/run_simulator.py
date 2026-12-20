"""Demo: keep 10 simulated devices online on the demo broker (see compose.yaml)."""
import time

from fleet.simulator import FleetSimulator

sim = FleetSimulator(broker_host="broker", broker_port=1883, n_devices=10).__enter__()
print("simulator: all idle =", sim.wait_all_idle(60), flush=True)
time.sleep(10**9)

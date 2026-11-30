from hp4145a_controller.hp4145a_old import HP4145A, HP4145AError

NUM_CYCLES = 2
VARIABLE = "V1"

with HP4145A(address=16) as analyzer:

    for cycle in range(NUM_CYCLES):

        print(f"\n--- Measurement {cycle + 1} ---")

        input("Complete and stop measurement, then press Enter: ")

        try:
            readings = analyzer.get_data(VARIABLE)

            print(f"Received {len(readings)} samples")

            for index, reading in enumerate(readings):
                print(
                    f"Sample {index + 1}: "
                    f"{reading.value:.6f} V "
                    f"Status: {reading.status}"
                )

            analyzer.save_trace_csv(
                f"voltage_cycle_{cycle + 1}.csv",
                VARIABLE,
                readings
            )

        except HP4145AError as e:
            print(f"Error: {e}")

print("\nTest completed.")
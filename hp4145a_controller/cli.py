"""Run: python cli.py read | preview | configure | measure"""
from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path
from hp4145a_controller.hp4145a_old import HP4145A, HP4145AError


def main() -> None:
    p = argparse.ArgumentParser(description="HP 4145A controller through ugpibd Prologix")
    p.add_argument("action", choices=["status", "read-current", "read", "preview", "configure", "measure"], help="read is non-triggering")
    p.add_argument("--address", type=int, default=16)
    p.add_argument("--variable", default="I1", help="Variable name for read-current, default I1")
    p.add_argument("--source-smu", type=int, default=1)
    p.add_argument("--common-smu", type=int, default=3)
    p.add_argument("--start", type=float, default=0.0)
    p.add_argument("--stop", type=float, default=1.0)
    p.add_argument("--step", type=float, default=0.01)
    p.add_argument("--compliance", type=float, default=0.001, help="amps; max 0.001 A")
    p.add_argument("--output", default="results", help="directory for CSV and plot")
    args = p.parse_args()

    armed = args.action in ("configure", "measure")
    if armed:
        print("WARNING: This will change the live instrument configuration.")
        print("Keep outputs off; verify DUT, SMU/COM wiring, fixture and compliance with supervisor.")
        confirm = input("Type APPLY to send settings to the HP 4145A: ").strip()
        if confirm != "APPLY":
            print("Cancelled; nothing sent to the analyzer.")
            return
    if args.action == "measure":
        confirm = input("After verifying the fixture/interlock, type MEASURE to trigger one sweep: ").strip()
        if confirm != "MEASURE":
            print("Cancelled; nothing sent to the analyzer.")
            return

    # Preview works entirely offline; useful for inspecting the commands first.
    if args.action == "preview":
        dev = HP4145A(address=args.address)
        print(dev.configure_channels(args.source_smu, args.common_smu))
        print(dev.configure_sweep(args.start, args.stop, args.step, args.compliance))
        print(dev.set_integration_time("MEDIUM"))
        print(dev.configure_list_display())
        print("PREVIEW only. No instrument commands were sent.")
        return

    with HP4145A(address=args.address, allow_configuration=armed) as dev:
        if args.action == "status":
            status_byte = dev.serial_poll()
            print(f"GPIB address {args.address} serial-poll status: {status_byte} (0x{status_byte:02X})")
            print("Data Ready bit set:", bool(status_byte & 0x01))
            print("Note: this does not verify a complete measurement trace.")
            return
        if armed:
            print("Applying:", dev.configure_channels(args.source_smu, args.common_smu))
            print("Applying:", dev.configure_sweep(args.start, args.stop, args.step, args.compliance))
            print("Applying:", dev.set_integration_time("MEDIUM"))
            print("Applying:", dev.configure_list_display((f"V{args.source_smu}", f"I{args.source_smu}")))
            if args.action == "configure":
                print("Configured only; no sweep triggered.")
                return
            print("Triggering one sweep...")
            print("Data-ready status:", dev.measure(fixture_verified=True))

        output = Path(args.output)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        if args.action == "read-current":
            print(f"Reading stored {args.variable} data...")
            readings = dev.get_data(args.variable)
            print(f"Got {len(readings)} samples. Status: {dev.status_summary(readings)}")
            print("First samples:", readings[:5])
            if any(not r.valid for r in readings):
                print("WARNING: Flagged readings are not reliable for electrical analysis.")
            path = dev.save_trace_csv(output / f"{args.variable}_{stamp}.csv", args.variable, readings)
            print("CSV:", path)
            return

        v_name, i_name = f"V{args.source_smu}", f"I{args.source_smu}"
        print(f"Reading stored {v_name}, {i_name} traces...")
        voltage, current = dev.read_iv(v_name, i_name)
        flags = dev.status_summary(current)
        print(f"Received {len(current)} aligned points. Current status: {flags}")
        if any(not r.valid for r in voltage + current):
            print("WARNING: Non-N readings found (compliance/other measurement problems).")
            print("Do not use these results to calculate resistance until the setup is fixed.")
        if armed and len(current) != dev._last_sweep_points:
            raise HP4145AError(
                f"Expected {dev._last_sweep_points} points, got {len(current)}. "
                "Measurement may be incomplete; results not saved."
            )
        csv_path = dev.save_csv(output / f"iv_{stamp}.csv", voltage, current)
        print("CSV:", csv_path)
        try:
            print("Plot:", dev.plot_iv(output / f"iv_{stamp}.png", voltage, current))
        except HP4145AError as exc:
            print("Plot skipped:", exc)


if __name__ == "__main__":
    try:
        main()
    except (HP4145AError, OSError, ValueError) as exc:
        raise SystemExit(f"ERROR: {exc}")

# LaunchPad power measurement

Measure the current drawn by a TI LaunchPad using the EnergyTrace circuit in
its on-board XDS110-ET debug probe, from a notebook, from Python, or from the
command line. Code Composer Studio is not needed.

`energytrace.py` is one file and uses only the Python standard library.

## Installation

1. Python 3.8 or newer.
2. Download this repository (or just `energytrace.py` and `EnergyTrace.ipynb`).
3. libusb. If TI's CCStudio extension for VS Code is installed and has
   finished installing its tools, there is nothing to do: its copy is used.
   Otherwise install one:

   | OS | Command |
   |---|---|
   | any | `pip install libusb-package` |
   | macOS (alternative) | `brew install libusb` |
   | Linux (alternative) | `sudo apt install libusb-1.0-0` |

4. Linux only: allow access to the probe, then replug the board.

   ```
   sudo cp 71-ti-xds110.rules /etc/udev/rules.d/
   sudo udevadm control --reload-rules
   ```

5. Windows only: install TI's XDS110 USB driver (it comes with CCS, UniFlash,
   or TI's "XDS Emulation Software" package).
6. Notebook only: the VS Code Jupyter extension, which offers to install
   `ipykernel` the first time you run a cell.

Check the setup with the board plugged in:

```
python energytrace.py info
```

## Usage

Close CCS, UniFlash and any debug session first: only one program can use the
probe at a time. The target keeps running while you measure.

### Notebook

Open `EnergyTrace.ipynb` in VS Code and run the cells. A capture displays
itself as a plot.

### Python

```python
import energytrace

cap = energytrace.capture(duration=5)    # also: rate=, voltage=, hold_reset=, serial=
print(cap.summary())                     # mean, min, max, power, energy
cap.time, cap.current                    # lists: seconds and amps
cap.window(1.0, 2.0)                     # part of the capture, as a new capture
cap.fold(period=0.05)                    # average over one cycle of a repeating signal
cap.save_csv("run.csv")                  # time_s, current_mA, power_mW, energy_mJ
cap.save_raw("pulses.csv")               # raw data: time_s, pulses
```

`help(energytrace.capture)` and `help(energytrace.Capture)` list everything.

### Command line

```
python energytrace.py capture -d 10 --plot                  # 10 s, plot in the terminal
python energytrace.py capture -d 10 -o run.csv --svg run.svg
python energytrace.py capture -d 5 -r 100                   # 100 samples/s: smoother
python energytrace.py capture -d 3 --hold-reset             # MCU held in reset: board only
python energytrace.py capture -d 10 --fold 0.05 --plot      # one cycle of a 50 ms signal
python energytrace.py capture -d 5 --raw pulses.csv         # also save the raw pulse data
python energytrace.py plot run.csv --start 1 --end 3        # re-plot part of a saved file
```

`python energytrace.py capture --help` lists all options.

## Reading the results

- **Everything on the 3.3 V rail is measured**, not only the microcontroller.
  Remove the jumpers for circuits you are not using before measuring small
  currents (see the jumper table in your LaunchPad's user's guide).
- **The probe counts fixed packets of charge**, about 126 nC each. One packet
  per sample is 126 µA at 1000 samples/s and 12.6 µA at 100 samples/s, so
  lower rates resolve smaller currents. Long averages are much finer.
- **Voltage is assumed**, not measured (`voltage`, default 3.3 V).

## Supported hardware

LaunchPads whose on-board XDS110-ET reports hardware ID 0x28 or 0x2D
(`energytrace.py info` shows it). Developed and tested on an LP-MSPM0G3507 on
macOS; Linux and Windows use the same code but have not been tested. The standalone
LP-XDS110ET and XDS110 pod use a different circuit and are not supported.

## Tests

```
python -m unittest discover tests
```

These use a simulated probe and need no hardware.

## Acknowledgements

The probe's command set was documented by the
[lp-xds110et-power](https://github.com/HrMitrev/lp-xds110et-power) project
(which targets the standalone LP-XDS110ET). The pulse-mode stream format and
calibration were worked out for this tool by inspecting TI's EnergyTrace
library and the data from the board.

EnergyTrace and LaunchPad are trademarks of Texas Instruments. This project is
not affiliated with or endorsed by Texas Instruments.

## License

MIT; see `LICENSE`. Copyright (c) 2026 Caleb Kemere.

This is the author's own work and is not a product of Rice University. Rice
University provides no warranty or support for it and accepts no liability
arising from its use.

# ECE-4900
Photovoltaic analyzer integrating automated motion control, camera acquisition, and image stitching
https://github.com/berg/ugpibd
printf '++mode 1\n++loc 16\n' | nc -w 3 127.0.0.1 1234

This repository contains the software for our senior project, including motor control, imaging, and analyzer measurements. This guide explains how to download the project, make changes, and upload your work to GitHub.

## 1. First-time setup

Install [Git](https://git-scm.com/downloads) and make sure you have a GitHub account with write access to `ECE-4900`.

Open a terminal (or the terminal in VS Code) and run the following commands, replacing the example name and email with your own:

```bash
git config --global user.name "Your Name"
git config --global user.email "your-email@example.com"
```

## 2. Clone the repository

Navigate to the location on your computer where you want to save the project, then run:

```bash
git clone --recurse-submodules https://github.com/248JO/ECE-4900.git
cd ECE-4900
```

The `--recurse-submodules` option automatically downloads the `image_stitch` repository along with the rest of the project. You do not need to clone it separately.

If you already cloned the project without this option, open the `ECE-4900` folder and run:

```bash
git submodule update --init --recursive
```

If GitHub asks you to authenticate, follow the sign-in instructions. GitHub does not accept your normal account password for HTTPS Git pushes.

## 3. Pull the latest changes before working

From inside the `ECE-4900` folder, with no uncommitted changes, run:

```bash
git pull --no-rebase --no-recurse-submodules origin main
git submodule update --init --recursive
```

The first command downloads and merges the team's latest changes. The second updates the imaging code to the version selected by the team repository.

Always pull before starting new work to avoid working on outdated files.

## 4. Commit and push your changes

After editing and testing your files, run:

```bash
git status
```

This shows which files have changed. Stage only the files you intended to modify. For example, if you edited `main.cpp`:

```bash
git add main.cpp
git status
git commit -m "Update motor control code"
git push origin main
```

Replace the filename and commit message with the ones appropriate for your work. You can stage multiple files in one command by listing their paths.

- `git add`: selects the files to include in the commit.
- `git commit`: saves a snapshot of those changes locally.
- `git push`: uploads your commits to GitHub.

Avoid `git add .` because it may include generated files or unintended changes to the imaging submodule.

## 5. If your push is rejected

If someone else pushed changes before you, Git may reject your push. After committing your own work and making sure you have no other uncommitted changes, run:

```bash
git pull --no-rebase --no-recurse-submodules --no-edit origin main
git submodule update --init --recursive
git push origin main
```

If any command reports an error or a merge conflict, stop and contact a team member before continuing. Do not force push or reset the repository.

## 6. Important: the image_stitch submodule

`image_stitch/` is a separate Git repository maintained by the imaging lead. Team members can use the imaging software normally, but should not modify, commit, or push files inside this folder, or stage the folder itself in `ECE-4900` unless a change is needed and agreed upon.

## 7. Team guidelines

- Run Git commands from the main `ECE-4900` folder, not from `image_stitch/`.
- Pull before working and commit only your own intended changes.
- Use short, descriptive commit messages.
- Do not commit virtual environments, Python caches, `.DS_Store` files, or unnecessary generated output.
- Never use `git push --force` on the shared repository.


# HP 4145A Analyzer Control (GUI v2)

```bash
ugpibd --enable-prologix          # terminal 1 (hardware only)
source ~/gpib-env/bin/activate    # terminal 2
cd hp4145a_controller
python gui_v2.py                  # real analyzer
python gui_v2.py --simulate       # offline simulator (no hardware)
```

The original `gui.py` (v1.5.2) is unchanged.

## Workflow (mirrors the analyzer's pages)

1. **Channels**: set each SMU1–4 / VS1–2 / VM1–2 mode (V, I, COM, OFF), names and function
   (VAR1 / VAR2 / CONST). A VAR1 channel means a **sweep**; no VAR1 means a
   **time-domain (sampling)** measurement.
2. **Source**: every SMU has an always-editable output, current compliance and voltage
   compliance (a V source uses the I compliance, an I source the V compliance, marked ◀;
   a sweeping channel uses its row's compliance). Then VAR1 start/stop/step (linear or
   log), VAR2 steps for curve families, hold/delay time. Numbers accept `10m`, `100u`, etc.
3. **Measure/Display**: sampling wait/interval/readings, integration time, the analyzer
   screen (GRAPHICS axes or LIST variables), and what the PC graphs plot.
4. **Save**: save folder, auto-save, sample/operator notes.

Buttons: **▶ Single** (clear + measure once), **⊕ Append** (overlay a new trace),
**■ Stop** (sends `MD ME4`), **Preview commands** (shows the exact HP-IB commands without
sending anything), **Return to Local** (sends `++mode 1` / `++loc <GPIB address>` so the
front panel works again). Only the 4145A's own hardware ranges are checked.

## Reading data back

After a measurement the measured trace (e.g. `I1` for a voltage source) is read first and
the forced trace (`V1`) last, as in the original gui.py. COM-channel currents are read only
if you plot or list them. If a trace arrives in pieces the app keeps reading until all
expected points are in. If points are still missing, the status bar and log say
**Incomplete data**. If `V1` is not returned, the programmed setpoints are used and the
X axis says so. The exact analyzer replies are stored in the `.json` file
(`raw_analyzer_replies`) for diagnosis.

The log graph always spans at least three decades; otherwise data that varies by
less than a factor of 10 looks identical to the linear graph.

## Presets

Built-in: Resistor I-V, Solar cell I-V, Current vs Time, Voltage vs Time (read-only).
Use **Save As…** to keep your own; they are stored as JSON in `hp4145a_controller/presets/`.
**Import…** also accepts the `.json` written next to any saved measurement, which reloads
the exact settings used.

## Saved files

Each save writes `<prefix>_<timestamp>.csv` (data with `#` header lines; use
`pandas.read_csv(path, comment='#')`), `.json` (every setting, channel definitions,
commands sent, start/finish timestamps, warnings, compliance counts) and `.png`
(linear + log graphs).

## Status and warnings

The status lights show the serial-poll byte: data ready, busy, syntax error, illegal
program, emergency. The app polls after every setup command and stops on the first
rejected command, naming it. **COMPLIANCE** turns red when any reading carries a `C`/`T`
flag; those points are drawn as red × and listed in the log.

## Commands not yet tried on this analyzer

These command forms have already been accepted by this analyzer: channel definition sent
one item per line, linear `VR1` voltage sweeps, `VC`/`IC` constants, `SM WT;IN;NR;DM1`,
`XN`/`XT`/`YA`/`YB` and `IT`.

The rest come from the 4145A manual: current sweeps (`IR`), log sweeps, VAR2 (`VP`/`IP`),
VS/VM channels, `HT`/`DT` and LIST mode (`LI`). They are highlighted in orange in the
preview and review dialog. Check the analyzer screen the first time you use each one.

Run the tests with `python -m unittest discover -s tests`.

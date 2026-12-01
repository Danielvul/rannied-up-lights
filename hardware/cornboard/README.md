# cornboard v1 (OpenCorn test board)

The XIAO ESP32-C3 (soldered straight in by its own pins) and the Grove Vision AI V2 (pushed onto pins by its own
factory sockets) sit side by side. It also has
power, a 5 V level shifter for the LED data and locking plugs. 58 × 69.5 mm, 2 layers, ground fill on both sides.

![top](pictures/top.png)

## Files

| File | What |
|---|---|
| `cornboard_gerbers.zip` | Upload this to JLCPCB or PCBWay |
| `cornboard.kicad_pcb` | Open in KiCad to look around (PCB Editor, or View → 3D Viewer) |
| `make_board.py` | Places the parts and sets the wiring. Edit this, not the .kicad_pcb |
| `route.sh` | Rebuilds the board, autoroutes it with Freerouting, adds ground fill and runs KiCad's check |
| `pictures/` | Renders |

To rebuild after editing `make_board.py`, run `./route.sh`, then re-export with `kicad-cli pcb export gerbers` and
`kicad-cli pcb export drill` into `fab/` and re-zip.

## Tools you need

Only needed to change the board. Ordering just needs the zip. None of these are in this repo; get each from its
own project:

| Tool | Last used with | Where from | Where `route.sh` looks |
|---|---|---|---|
| KiCad | 10.0.8 | kicad.org (or `brew install --cask kicad`) | `/Applications/KiCad/KiCad.app`, or set `KICAD=` |
| Java | OpenJDK 27 | `brew install openjdk` | `/opt/homebrew/opt/openjdk/bin/java`, or set `JAVA=` |
| Freerouting | 2.5.0 | the `freerouting-<version>.jar` from github.com/freerouting/freerouting/releases (only there) | newest jar in `~/Tools/freerouting/`, or set `FREEROUTING=` |

Newer versions are fine; nothing in the code names a version. `route.sh` stops with a message if a tool is missing,
and prints which Freerouting it used. A new Freerouting may route the tracks a little differently, so look at the
pictures again after re-routing.

KiCad's own footprint libraries (installed with KiCad) supply every part shape, so nothing else needs downloading.

Check result: no gaps, no shorts, no clearance errors. One note remains: U1 pin 1 (ground) reaches the ground fill on
the bottom side only, which is fine.

## Wiring

- J5, J6: the XIAO's own header pins go through these holes and are soldered. That leaves one push-in contact
  per wire (the V2's sockets), the same as stacking.

- XIAO pin n goes to V2 pin n, the same as stacking them. Checked against Seeed's own V2 layout: the V2's 5 V
  (VMAIN, pin 14) is its top-left pin when it lies face up with USB at the top.
- **USB-C (J1)** is power only. Its 5 V passes through the 3 A fuse (F1), then:
  - straight to the strip and ring plugs, with the 1000 µF capacitor (C1);
  - through the diode (D1) to both modules' 5 V pin. The diode stops the XIAO's own USB from feeding the LEDs, and
    stops this supply pushing back into a laptop.
- **Level shifter (U1, 74AHCT125, in a socket)**: D0 → buffer 1 → 330 Ω → RING data. D2 → buffer 2 → 330 Ω →
  STRIP data. It runs from the modules' 5 V, so it also works with only the XIAO's USB plugged in. In that case the
  LEDs get no power.
- **Speaker (J4)**: S = D1, + = the jumper, − = ground. The jumper (JP1) picks 3.3 V (top two pins) or 5 V (bottom
  two).

## Plugs (JST XH, 2.5 mm, locking)

| Plug | Pin 1 | Pin 2 | Pin 3 |
|---|---|---|---|
| STRIP (J2) | 5 V | data | ground |
| RING (J3) | 5 V | data | ground |
| SPEAKER (J4) | signal | + | − |

Pin 1 is the left pin, seen with the board the right way up. Each lead needs a crimped XH housing in this order.

## Parts

See [parts_list.md](parts_list.md). The board maker fits only the USB-C socket (its pads are about 1 mm apart);
everything else is through-hole and easy to solder. `pictures/factory_fitted.png` shows the board as it arrives.

## Ordering

Upload `cornboard_gerbers.zip` to JLCPCB or PCBWay. Use the defaults: 2 layers, 1.6 mm, any colour. The smallest
order is usually 5 boards.

## Before plugging the modules in

1. Fit the parts and plug USB-C into a charger, with no modules and no LEDs.
2. Measure: XIAO socket pin 14 (top right) to pin 13 should read about 4.7–4.8 V. That's 5 V less the diode's drop.
   The STRIP and RING 5 V pins should read about 5 V.
3. Only then plug in the XIAO, the V2 and the LEDs.

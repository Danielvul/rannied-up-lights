# Builds cornboard, the OpenCorn test board: the XIAO ESP32-C3 and the Grove Vision AI V2 side by side in sockets,
# with power, a level shifter for the LEDs and locking plugs. Run with KiCad's own Python:
#   /Applications/KiCad/KiCad.app/Contents/Frameworks/Python.framework/Versions/Current/bin/python3 make_board.py
# Then route.sh autoroutes it and checks it.
#
# Millimetres, origin top left, y down. Both modules sit with their USB at the top edge.

import json
import os
import pcbnew

HERE = os.path.dirname(os.path.abspath(__file__))
FOOTPRINTS = "/Applications/KiCad/KiCad.app/Contents/SharedSupport/footprints"
BOARD_W, BOARD_TOP, BOARD_H = 58, -1.5, 68  # 1.5 mm spare above the modules keeps tracks off the edge

# XIAO pin n is wired to V2 pin n
PIN_NETS = {1: "D0_RING", 2: "D1_SPK", 3: "D2_STRIP", 4: "D3", 5: "D4_SDA", 6: "D5_SCL", 7: "D6_TX",
            8: "D7_RX", 9: "D8", 10: "D9", 11: "D10", 12: "3V3", 13: "GND", 14: "+5V"}

# Net classes: the router reads these widths
NET_CLASSES = {
    "Power": {"nets": ["VIN"], "track_width": 1.5, "clearance": 0.3, "via_diameter": 1.2, "via_drill": 0.6},
    # VBUS is short and has to reach the USB-C pads, which are only 0.76 mm wide
    "Plug": {"nets": ["VBUS"], "track_width": 0.8, "clearance": 0.2, "via_diameter": 1.0, "via_drill": 0.5},
    "Supply": {"nets": ["+5V", "3V3", "GND", "SPK_VCC"], "track_width": 0.6, "clearance": 0.25,
               "via_diameter": 1.0, "via_drill": 0.5},
}

board = pcbnew.BOARD()
nets = {}


def mm(x, y):
    return pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y))


def net(name):
    if name not in nets:
        n = pcbnew.NETINFO_ITEM(board, name)
        board.Add(n)
        nets[name] = n
    return nets[name]


def place(ref, lib, name, x, y, pad_nets, value="", rotation=0):
    fp = pcbnew.FootprintLoad(f"{FOOTPRINTS}/{lib}.pretty", name)
    fp.SetReference(ref)
    fp.SetValue(value or name)
    fp.SetPosition(mm(x, y))
    if rotation:
        fp.SetOrientationDegrees(rotation)
    board.Add(fp)
    for pad in fp.Pads():
        n = pad_nets.get(pad.GetNumber())
        if n:
            pad.SetNet(net(n))
    fp.Value().SetVisible(False)
    return fp


def line(x1, y1, x2, y2, layer=pcbnew.F_SilkS, width=0.15):
    s = pcbnew.PCB_SHAPE(board)
    s.SetShape(pcbnew.SHAPE_T_SEGMENT)
    s.SetStart(mm(x1, y1))
    s.SetEnd(mm(x2, y2))
    s.SetLayer(layer)
    s.SetWidth(pcbnew.FromMM(width))
    board.Add(s)


def rect(x1, y1, x2, y2, layer=pcbnew.F_SilkS, width=0.15):
    line(x1, y1, x2, y1, layer, width)
    line(x2, y1, x2, y2, layer, width)
    line(x2, y2, x1, y2, layer, width)
    line(x1, y2, x1, y1, layer, width)


def text(s, x, y, size=1.0, layer=pcbnew.F_SilkS):
    t = pcbnew.PCB_TEXT(board)
    t.SetText(s)
    t.SetPosition(mm(x, y))
    t.SetLayer(layer)
    t.SetTextSize(mm(size, size))
    t.SetTextThickness(pcbnew.FromMM(size * 0.15))
    board.Add(t)


# Board edge
rect(0, BOARD_TOP, BOARD_W, BOARD_H, pcbnew.Edge_Cuts, 0.1)

# No tracks within 0.8 mm of the edge, whatever the router does
EDGE_KEEP = 0.8
layers = pcbnew.LSET()
layers.AddLayer(pcbnew.F_Cu)
layers.AddLayer(pcbnew.B_Cu)
for x1, y1, x2, y2 in [(0, BOARD_TOP, BOARD_W, BOARD_TOP + EDGE_KEEP), (0, BOARD_H - EDGE_KEEP, BOARD_W, BOARD_H),
                       (0, BOARD_TOP, EDGE_KEEP, BOARD_H), (BOARD_W - EDGE_KEEP, BOARD_TOP, BOARD_W, BOARD_H)]:
    keep = pcbnew.ZONE(board)
    keep.SetIsRuleArea(True)
    keep.SetLayerSet(layers)
    keep.SetDoNotAllowTracks(True)
    keep.SetDoNotAllowVias(True)
    keep.SetDoNotAllowZoneFills(False)
    keep.SetDoNotAllowPads(False)
    keep.SetDoNotAllowFootprints(False)
    outline = keep.Outline()
    outline.NewOutline()
    for x, y in [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]:
        outline.Append(pcbnew.FromMM(x), pcbnew.FromMM(y))
    board.Add(keep)



# XIAO ESP32-C3, its own pins soldered straight into these holes (no socket). Pin 1 (D0) is 2.921 mm from its USB edge
XIAO_LEFT, XIAO_RIGHT, XIAO_TOP = 9.27, 24.51, 2.921
place("J5", "Connector_PinHeader_2.54mm", "PinHeader_1x07_P2.54mm_Vertical", XIAO_LEFT, XIAO_TOP,
      {str(k): PIN_NETS[k] for k in range(1, 8)}, "XIAO D0-D6").Models().clear()  # bare holes
place("J6", "Connector_PinHeader_2.54mm", "PinHeader_1x07_P2.54mm_Vertical", XIAO_RIGHT, XIAO_TOP,
      {str(k): PIN_NETS[15 - k] for k in range(1, 8)}, "XIAO 5V-D7").Models().clear()
rect(XIAO_LEFT - 1.27, 0, XIAO_RIGHT + 1.27, 20.955, pcbnew.F_Fab)
text("XIAO", 16.9, 9, 1.2)
text("USB UP", 16.9, 11.5, 0.9)

# Grove Vision AI V2, face up, USB at the top and camera cable at the bottom. Its own female sockets go onto
# these male pins. Seen from above its left column is pins 14..8 and its right column pins 1..7
V2_LEFT, V2_RIGHT, V2_TOP = 32.438, 47.678, 2.907
place("J7", "Connector_PinHeader_2.54mm", "PinHeader_1x07_P2.54mm_Vertical", V2_LEFT, V2_TOP,
      {str(k): PIN_NETS[15 - k] for k in range(1, 8)}, "V2 5V-D7").Models().clear()  # bare holes; a male pin strip is soldered in here
place("J8", "Connector_PinHeader_2.54mm", "PinHeader_1x07_P2.54mm_Vertical", V2_RIGHT, V2_TOP,
      {str(k): PIN_NETS[k] for k in range(1, 8)}, "V2 D0-D6").Models().clear()  # bare holes; a male pin strip is soldered in here
rect(30, 0, 50, 40, pcbnew.F_Fab)
line(30, 0, 30, 40)
line(50, 0, 50, 40)
line(30, 40, 50, 40)
text("VISION AI V2", 40, 22, 1.2)
text("USB UP, CAMERA DOWN", 40, 25, 0.8)
text("5V", 28.6, XIAO_TOP, 0.8)

# 74AHCT125 lifts the 3.3 V LED data to 5 V. It runs from the boards' 5 V, so it also works on the XIAO's USB alone. Buffer 1: ring (D0). Buffer 2: strip (D2). 3 and 4 unused
U1_X, U1_Y = 10, 25
place("U1", "Package_DIP", "DIP-14_W7.62mm_Socket", U1_X, U1_Y,
      {"1": "GND", "2": "D0_RING", "3": "RING_BUF", "4": "GND", "5": "D2_STRIP", "6": "STRIP_BUF", "7": "GND",
       "9": "GND", "10": "GND", "12": "GND", "13": "GND", "14": "+5V"}, "74AHCT125")
place("C3", "Capacitor_THT", "C_Disc_D5.0mm_W2.5mm_P5.00mm", 20.5, 23.5, {"1": "+5V", "2": "GND"}, "100nF")
place("R1", "Resistor_THT", "R_Axial_DIN0207_L6.3mm_D2.5mm_P7.62mm_Horizontal", 20.5, 29, {"1": "RING_BUF", "2": "RING_DATA"}, "330R")
place("R2", "Resistor_THT", "R_Axial_DIN0207_L6.3mm_D2.5mm_P7.62mm_Horizontal", 20.5, 33.5, {"1": "STRIP_BUF", "2": "STRIP_DATA"}, "330R")
place("C4", "Capacitor_THT", "C_Disc_D5.0mm_W2.5mm_P5.00mm", 20.5, 38.5, {"1": "+5V", "2": "GND"}, "100nF")

# Power in: USB-C, power only. 5.1k on each CC pin asks the charger for 5 V
place("J1", "Connector_USB", "USB_C_Receptacle_GCT_USB4125-xx-x_6P_TopMnt_Horizontal", 14, 63.5,
      {"A9": "VBUS", "B9": "VBUS", "A12": "GND", "B12": "GND", "A5": "CC1", "B5": "CC2", "SH": "GND"}, "USB-C power")
place("R3", "Resistor_THT", "R_Axial_DIN0207_L6.3mm_D2.5mm_P7.62mm_Horizontal", 3, 46.5, {"1": "CC1", "2": "GND"}, "5k1")
place("R4", "Resistor_THT", "R_Axial_DIN0207_L6.3mm_D2.5mm_P7.62mm_Horizontal", 3, 51.5, {"1": "CC2", "2": "GND"}, "5k1")
place("F1", "Fuse", "Fuse_Bourns_MF-RHT300", 21.5, 46.5, {"1": "VBUS", "2": "VIN"}, "PTC 3A")
# The diode stops the XIAO's own USB feeding the LEDs, and stops this supply pushing into a laptop
place("D1", "Diode_THT", "D_DO-41_SOD81_P10.16mm_Horizontal", 31, 51.5, {"1": "+5V", "2": "VIN"}, "1N5819", rotation=180)
place("C2", "Capacitor_THT", "CP_Radial_D6.3mm_P2.50mm", 22, 58.5, {"1": "+5V", "2": "GND"}, "100uF")
place("C1", "Capacitor_THT", "CP_Radial_D10.0mm_P5.00mm", 30.5, 61.5, {"1": "VIN", "2": "GND"}, "1000uF")

# Plugs. JST XH, locking. Pin 1 on the left
place("J2", "Connector_JST", "JST_XH_B3B-XH-A_1x03_P2.50mm_Vertical", 43, 46, {"1": "VIN", "2": "STRIP_DATA", "3": "GND"}, "STRIP")
place("J3", "Connector_JST", "JST_XH_B3B-XH-A_1x03_P2.50mm_Vertical", 43, 53, {"1": "VIN", "2": "RING_DATA", "3": "GND"}, "RING")
place("J4", "Connector_JST", "JST_XH_B3B-XH-A_1x03_P2.50mm_Vertical", 43, 60, {"1": "D1_SPK", "2": "SPK_VCC", "3": "GND"}, "SPEAKER")
text("STRIP", 54.3, 45.3, 0.9)
text("5V D G", 54.3, 46.9, 0.8)
text("RING", 54.3, 52.3, 0.9)
text("5V D G", 54.3, 53.9, 0.8)
text("SPEAKER", 54.0, 59.3, 0.8)
text("S + -", 54.3, 60.9, 0.8)
# Speaker supply: jumper 1-2 for 3.3 V, 2-3 for 5 V
place("JP1", "Connector_PinHeader_2.54mm", "PinHeader_1x03_P2.54mm_Vertical", 54.5, 30, {"1": "3V3", "2": "SPK_VCC", "3": "+5V"}, "SPK 3V3/5V")
text("SPK", 54.5, 26.4, 0.8)
text("3V3", 54.5, 28.1, 0.8)
text("5V", 54.5, 37.6, 0.8)

for i, (x, y) in enumerate([(3.5, 2.5), (54.5, 2.5), (3.5, 64.5), (54.5, 65)]):
    place(f"H{i + 1}", "MountingHole", "MountingHole_3.2mm_M3", x, y, {}, "M3")

# Plug labels say what each one is, so their reference numbers are hidden
for fp in board.GetFootprints():
    if fp.GetReference() in ("J2", "J3", "J4", "JP1") or fp.GetReference().startswith("H"):
        fp.Reference().SetVisible(False)

text("cornboard v1", 40, 41.8, 1.0)

path = os.path.join(HERE, "cornboard.kicad_pcb")
board.Save(path)

# Project file with the net classes, so the router and the checks use the right widths
default = {"name": "Default", "track_width": 0.3, "clearance": 0.2, "via_diameter": 0.8, "via_drill": 0.4,
           "microvia_diameter": 0.3, "microvia_drill": 0.1, "diff_pair_width": 0.2, "diff_pair_gap": 0.25,
           "diff_pair_via_gap": 0.25, "wire_width": 6, "bus_width": 12, "line_style": 0, "schematic_color": "rgba(0, 0, 0, 0.000)",
           "pcb_color": "rgba(0, 0, 0, 0.000)", "priority": 2147483647}
classes = [default]
patterns = []
for i, (name, c) in enumerate(NET_CLASSES.items()):
    cls = dict(default, name=name, priority=i, **{k: v for k, v in c.items() if k != "nets"})
    classes.append(cls)
    patterns += [{"netclass": name, "pattern": n} for n in c["nets"]]
project = {"meta": {"filename": "cornboard.kicad_pro", "version": 3},
           "net_settings": {"classes": classes, "meta": {"version": 4}, "netclass_patterns": patterns,
                            "netclass_assignments": None},
           "board": {"design_settings": {"rules": {"min_clearance": 0.2, "min_track_width": 0.2,
                                                   "min_via_diameter": 0.6, "min_through_hole_diameter": 0.3,
                                                   "min_copper_edge_clearance": 0.5, "min_hole_to_hole": 0.25}}}}
with open(os.path.join(HERE, "cornboard.kicad_pro"), "w") as f:
    json.dump(project, f, indent=2)
print("saved", path)

# Step 2 after make_board.py. Run with KiCad's Python, with the step as the argument:
#   export  writes cornboard.dsn for Freerouting
#   import  reads cornboard.ses back, adds the ground fill on both sides and saves
import os
import sys
import pcbnew

HERE = os.path.dirname(os.path.abspath(__file__))
PCB = os.path.join(HERE, "cornboard.kicad_pcb")
step = sys.argv[1]
board = pcbnew.LoadBoard(PCB)

if step == "export":
    ok = pcbnew.ExportSpecctraDSN(board, os.path.join(HERE, "cornboard.dsn"))
    print("dsn written" if ok else "dsn export FAILED")

elif step == "import":
    ok = pcbnew.ImportSpecctraSES(board, os.path.join(HERE, "cornboard.ses"))
    print("ses read" if ok else "ses import FAILED")
    for z in list(board.Zones()):
        if not z.GetIsRuleArea():  # keep the edge border, redo the ground fill
            board.Remove(z)
    gnd = board.FindNet("GND")
    edge = board.GetBoardEdgesBoundingBox()
    x0, y0, x1, y1 = edge.GetLeft(), edge.GetTop(), edge.GetRight(), edge.GetBottom()
    for layer in (pcbnew.F_Cu, pcbnew.B_Cu):
        z = pcbnew.ZONE(board)
        z.SetLayer(layer)
        z.SetNet(gnd)
        z.SetLocalClearance(pcbnew.FromMM(0.3))
        z.SetMinThickness(pcbnew.FromMM(0.25))
        z.SetPadConnection(pcbnew.ZONE_CONNECTION_THERMAL)
        outline = z.Outline()
        outline.NewOutline()
        for x, y in [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]:
            outline.Append(x, y)
        board.Add(z)
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    board.Save(PCB)
    print("saved with ground fill")

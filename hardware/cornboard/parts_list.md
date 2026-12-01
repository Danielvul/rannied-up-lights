# cornboard v1 parts list

Goes with `cornboard_gerbers.zip`. Quantities are for one board.

## Fitted by the board maker

| Ref | Part | Qty |
|---|---|---|
| J1 | USB-C socket, power only, 6 pin: GCT USB4125-GF-A, or the closest 6-pin top-mount power-only USB-C in their catalogue | 1 |

## You buy and solder

| Ref | Part | Qty | Notes |
|---|---|---|---|
| J7, J8 | Male pin header, 1×7, 2.54 mm, straight | 2 | The V2's own sockets push onto these. A 1×40 strip snapped to length works |
| U1 | 74AHCT125N chip, DIP-14 | 1 | Optional: leave it out and link pin 2→3 and 5→6 in the socket |
| U1 | DIP-14 IC socket | 1 | Always fit this |
| R1, R2 | 330 Ω resistor, ¼ W | 2 | |
| R3, R4 | 5.1 kΩ resistor, ¼ W | 2 | Tells a USB-C charger to give 5 V |
| C1 | 1000 µF electrolytic, 10 V or more, 10 mm wide, 5 mm lead spacing | 1 | Long leg in the + hole |
| C2 | 100 µF electrolytic, 10 V or more, 6.3 mm wide, 2.5 mm lead spacing | 1 | Long leg in the + hole |
| C3, C4 | 100 nF ceramic, 5 mm lead spacing | 2 | Either way round |
| D1 | 1N5819 Schottky diode | 1 | Stripe at the end marked K |
| F1 | Resettable fuse, Bourns MF-RHT300 (3 A hold) | 1 | Either way round |
| J2, J3, J4 | JST XH 3-pin socket, vertical (B3B-XH-A) | 3 | |
| JP1 | Male pin header, 1×3, 2.54 mm, plus 1 jumper cap | 1 | |
| | M3 screws and standoffs | 4 | |

## For the leads

| Part | Qty | Notes |
|---|---|---|
| JST XH 3-pin housing | 3 | One each for the strip, ring and speaker leads |
| JST XH crimp contacts | 9 or more | Get spares; a crimp tool or pre-crimped leads makes this easy |

Pin order on the board: STRIP and RING are 5V, data, ground. SPEAKER is signal, +, −. Pin 1 is on the left.

## Already have

- XIAO ESP32-C3: its own pins solder straight into J5 and J6.
- Grove Vision AI V2: pushes onto J7 and J8.
- Jaycar XC3744 speaker module, the LED strip and the LED ring.
- A USB-C phone charger, 3 A if the LEDs will be bright.

## Where to buy (found 30 Nov 2026, prices in NZD, sale prices may be one per shopper)

| Part | Link | Price | Pack |
|---|---|---|---|
| Pin headers + jumper caps kit | https://www.aliexpress.com/item/1005010805283720.html | $1.99 | 139 pcs |
| 74AHCT125N (cheap, may be relabelled) | https://www.aliexpress.com/item/1005013359420009.html | $1.97 | 10 |
| 74AHCT125N (genuine TI) | LCSC C354152 | | |
| DIP-14 sockets | https://www.aliexpress.com/item/33053008599.html | $3.31 | 10 |
| 330R and 5.1k resistors (pick each value) | https://www.aliexpress.com/item/33018946180.html | $3.53 each | 100 |
| 1000 µF 16 V, 10 mm | https://www.aliexpress.com/item/1005006462012898.html | $4.79 | 10 |
| 100 µF 25 V, 6.3 mm | https://www.aliexpress.com/item/1005004304661512.html | $1.64 | 10 |
| 100 nF, 5.08 mm spacing (pick "104 0.1UF") | https://www.aliexpress.com/item/32863633506.html | $4.69 | 50 |
| 1N5819 | https://www.aliexpress.com/item/1005008686120262.html | $3.19 | 50 |
| 3 A fuse, genuine Bourns MF-RHT300 (fits for sure) | https://www.lcsc.com/product-detail/C3762285.html | | |
| 3 A fuse, RGEF300 copy (no sizes listed) | https://www.aliexpress.com/item/32833144039.html | $6.29 | 10 |
| XH 3-pin leads + PCB sockets (pick XH2.54, 3P) | https://www.aliexpress.com/item/1005009087160808.html | $1.97 | 10 sets |
| XH 3-pin lead, 22 AWG, for the LED strip (pick 3P, single head) | https://www.aliexpress.com/item/1005010789767450.html | $1.97 | 10 |
| M3 standoff kit | https://www.aliexpress.com/item/1005007240007661.html | $3.18 | 176 pcs |
| USB-C 6P for the board maker to fit (same pad layout as our footprint) | LCSC C456012 (or genuine GCT USB4125-GF-A, C3151650) | | |

Avoid 3 A fuses sold as "MF-R300" or "RUEF300": they are 11–12 mm wide and won't fit.

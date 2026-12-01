# wifi_setup: saved networks and a setup page for the camera's XIAO

A tab in `xiao_bridge/` (integrated 2026-11-30; `xiao_bridge/wifi_setup.ino` is a copy of this one, so change it
here and copy it over). It lets the camera join a new house's WiFi without
re-flashing: join the board's own "BoardCam" network with a phone or laptop, open
http://192.168.4.1, pick the network, type its password, save. The board restarts and joins it.

Files:

- `wifi_setup.ino`: the module (copy it into `xiao_bridge/` as a tab).
- `wifi_setup_test/wifi_setup_test.ino`: a small sketch that uses it with placeholder settings.
  `wifi_setup_test/wifi_setup.ino` is a symlink to `../wifi_setup.ino`, so there's one copy.

## How it works

At boot, `startWifi()`:

1. Scans once (about 1.5 s).
2. Tries the saved networks in order, newest first (up to 3, kept in flash with Preferences,
   namespace `wifi`, keys `s0..s2` / `p0..p2`), then `WIFI_SSID` from `secrets.h`. A network not
   in the scan is skipped straight away, so a new house no longer costs 15 s per missing network.
   If the scan fails or finds nothing, every network is tried anyway. Each try gives up after 15 s.
   If `WIFI_SSID` is also saved, only the saved copy is tried (its password is newer).
3. If none joins: starts "BoardCam" with `AP_PASSWORD` at 192.168.4.1, as before (now in AP+STA
   mode: the station half is only used to scan for the setup page).

`setupPortalBegin()` (once, after `startWifi()`) does nothing on a home network. On BoardCam it
starts a web server on port 80 and a background scan. `setupPortalLoop()` (every pass of
`loop()`) serves one request step at a time and never waits, so the camera bridge on port 3333
keeps running while the page is used.

The page (about 2 KB of plain HTML, no scripts, no outside files, phone-sized):

- Nearby networks as a pick list (strongest first, one line per name, hidden networks left
  out), or type a name. Password field. "Save and restart".
- "Scan again".
- Saved networks by name, each with "Forget". The network built into the firmware is shown by
  name only. Passwords are never shown or sent back.

After a save the board answers "Saved. Restarting now to join ..." and restarts 1.5 s later. If
the new network can't be joined, BoardCam comes back, so a wrong password is never a lock-out.

Helpers you can use elsewhere:

```cpp
bool savedWifi(int i, char *ssid, char *pass);   // slot i (0 = newest) into ssid[33], pass[65]; false if empty
void saveWifi(const char *ssid, const char *pass); // add as newest; same name replaced; oldest drops off
void forgetWifi(const char *ssid);
```

## Security: what was chosen and why

The gate is the BoardCam password (`AP_PASSWORD`, WPA2). The page exists only while the board
runs BoardCam, never on a home network, so only someone who already knows that password, and is
in WiFi range, can reach it. Someone in that position could already use the camera bridge, so
the page doesn't widen access.

A separate setup code (shown only on USB serial) was considered and left out: the point is to set
up WiFi at a new house with just a phone, and needing a USB cable for the code defeats that. It
would only help if `AP_PASSWORD` leaked, and then changing `AP_PASSWORD` is the fix.

On top of the password:

- No page at all if `AP_PASSWORD` is shorter than 8 characters (the core would make BoardCam an
  open network). The serial log says so.
- Changes (save, forget, scan) are POST only. Every GET just shows the page; unknown paths
  redirect to `/`. A link can't change anything.
- Each form carries a random 64-bit code made fresh every boot; a POST without it is refused
  (stops another web page in the same browser posting to 192.168.4.1).
- The `Host` header must be `192.168.4.1` or `<HOSTNAME>.local` (stops DNS-rebinding tricks).
- At most one change every 2 s (including refused ones).
- Saved passwords are never sent back, printed, or logged. Network names from the scan come from
  anyone nearby, so they're HTML-escaped before they go into the page.
- `WiFi.persistent(false)`: the ESP's own WiFi store doesn't keep a second copy of passwords.

Not covered: passwords are stored in NVS unencrypted (anyone with the board and a USB cable can
read flash). That's the same as `secrets.h` being in the firmware today.

## Memory cost

Measured with arduino-cli, ESP32 core 3.3.12, `esp32:esp32:XIAO_ESP32C3`:

| Build | Flash | Static RAM |
| --- | --- | --- |
| xiao_bridge as of today (snapshot copy, placeholder secrets) | 1,066,125 B (81%) | 52,800 B |
| same, with wifi_setup integrated as below | 1,104,341 B (84%) | 52,864 B |
| **added** | **+38.2 KB** | **+64 B** |
| wifi_setup_test (standalone) | 993,453 B (75%) | 36,828 B |
| same test, with xiao_bridge's old startWifi() instead | 933,475 B (71%) | 35,500 B |

Both compile with no warnings from the module (`--warnings all`).

Heap at run time:

- On a home network: nothing kept. The boot scan list is freed before `startWifi()` returns,
  and the web server is never created.
- On BoardCam: the web server object (420 B) plus its listening socket, the nearby list
  (12 x 36 B = 432 B), roughly 1-1.5 KB in all. Each page request briefly uses a few KB more
  (the request and one connection), freed when it ends. A scan briefly holds the core's list
  (about 80 B per network) until it's copied.

The test sketch prints free heap before and after `startWifi()` and `setupPortalBegin()` and
every 10 s (with the lowest seen), so the real numbers can be read on the board.

## Integrating into xiao_bridge (done 2026-11-30, all five steps as written; compiled, not yet run on the board)

1. Copy `wifi_setup.ino` into `training/xiao_bridge/`.
2. In `xiao_bridge.ino`, delete the whole existing `startWifi()` function (from
   `void startWifi() {` down to its closing `}`, just above `// Restart the V2 so both boards
   start clean`). The module's `startWifi()` replaces it; the call in `setup()` stays as is.
3. In `setup()`, after `server.begin();` (and `server.setNoDelay(true);`), add:
   ```cpp
   setupPortalBegin();  // wifi_setup.ino: only does anything on the BoardCam network
   ```
4. In `loop()`, after `updateStrip();`, add:
   ```cpp
   setupPortalLoop();
   ```
5. Optional: update the header comment's "WiFi:" paragraph, e.g. "Networks saved from the setup
   page are tried first, then the one in secrets.h. If none is in range the XIAO starts BoardCam;
   join it and open http://192.168.4.1 to add one."

Nothing else changes: `secrets.h` keeps the same three names (`WIFI_SSID`, `WIFI_PASSWORD`,
`AP_PASSWORD`), `HOSTNAME` is already defined, and the reconnect check in `loop()` still only
runs in station mode (`WIFI_AP_STA` doesn't match `WIFI_STA`). These steps were tried on a
snapshot copy of today's sketch (outside the repo) and it compiled.

Behaviour changes to know about:

- Boot is about 1.5 s longer on a home network (the scan), and much shorter at a new house (no
  15 s wait for a network that isn't there).
- Hidden networks (no name broadcast) are only tried when the scan finds nothing at all. If the
  home network is hidden, say so and the "not in range" skip can be turned off.
- On BoardCam, "Scan again" briefly visits other channels. Phones normally stay connected, but
  the camera stream to a laptop on BoardCam may stutter for a second or two.
- A slow or stuck browser can hold one `setupPortalLoop()` call for up to the WebServer's 5 s
  timeout while it reads a request. In practice requests arrive at once; the V2's 1.2 s serial
  buffer covers normal stalls. Only on BoardCam.

## Testing on the board later

Compile (no upload needed to check):

```
arduino-cli compile -b esp32:esp32:XIAO_ESP32C3 training/esp_modules/wifi_setup/wifi_setup_test
```

On the bench (needs the USB port free):

1. Upload `wifi_setup_test` and open the serial monitor at 115200. It lists saved networks
   (none), fails to find the placeholder network, and starts "BoardCam-test" (password
   `boardcam-test`). It prints free memory at each step.
2. Join BoardCam-test from a phone, open http://192.168.4.1. Check the nearby list, then save
   your network with a wrong password: it should restart, fail, and come back as BoardCam-test.
3. Save it with the right password: it should restart and join (serial shows the IP).
4. Serial commands: `l` lists saved names (password length only), `c` forgets all, `r` restarts.
5. Checks worth doing: forget works; saving a 4th network drops the oldest; saving the same name
   twice keeps one entry; refreshing after Save doesn't save again; a GET to `/save` changes
   nothing; free memory stays steady while reloading the page many times.

Then, after integrating, the same on the real camera with `xiao_bridge` (BoardCam, `AP_PASSWORD`),
and check the viewer still streams over `socket://192.168.4.1:3333` while the setup page is open.

Note: the test sketch shares the "wifi" NVS namespace, so networks saved while testing stay
saved when the real bridge is flashed. Press `c` before flashing if that's not wanted.

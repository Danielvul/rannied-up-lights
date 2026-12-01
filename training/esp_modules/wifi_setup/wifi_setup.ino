/*
  WiFi setup: saved home networks, plus a setup page on the board's own network.

  Up to 3 networks are kept in flash (NVS), newest first. At boot startWifi() scans once, then
  joins the first one it can see: the saved ones, then WIFI_SSID from secrets.h. If none of them
  works it starts its own network "BoardCam" (password AP_PASSWORD) at 192.168.4.1, and while
  that's up a setup page at http://192.168.4.1 lets a phone or laptop pick a network, type its
  password and save it. The board then restarts and joins it.

  Needs from the main sketch: WIFI_SSID, WIFI_PASSWORD, AP_PASSWORD (secrets.h) and HOSTNAME.
  Call setupPortalBegin() once after startWifi() and setupPortalLoop() from loop(); both do
  nothing unless the board is running its own network, so the home network never sees the page.

  Safety: only people who know AP_PASSWORD can reach the page (no page at all if the password is
  shorter than 8 characters, as that would make BoardCam an open network). Changes only happen on
  a POST that carries a code from the page (new each boot) and names the board's own address, so
  a link or another web page can't change anything. At most one change every 2 s. Saved passwords
  never leave the board: the page shows network names only.
*/

#include <Preferences.h>
#include <WebServer.h>

#ifndef AP_SSID
#define AP_SSID "BoardCam"
#endif
#define NET_SLOTS 3          // saved networks kept
#define JOIN_MS 15000        // give up on a network after this long
#define SCAN_CHANNEL_MS 100  // per channel: about 1.5 s for a whole scan
#define NEARBY_MAX 12        // networks shown on the setup page
#define CHANGE_GAP_MS 2000   // at most one change (save, forget, scan) this often
#define RESTART_MS 1500      // after a save: time for the reply to reach the phone

Preferences wifiPrefs;

// Saved network i (0 = newest) into ssid[33] and pass[65]. False if that slot is empty.
bool savedWifi(int i, char *ssid, char *pass) {
  char key[3] = {'s', char('0' + i), 0};
  ssid[0] = pass[0] = 0;
  if (i < 0 || i >= NET_SLOTS || !wifiPrefs.begin("wifi", true)) return false;  // no saves yet
  wifiPrefs.getString(key, ssid, 33);
  key[0] = 'p';
  wifiPrefs.getString(key, pass, 65);
  wifiPrefs.end();
  return ssid[0];
}

// Write the whole list: slots past n are cleared.
void writeSaved(char ssids[][33], char passes[][65], int n) {
  wifiPrefs.begin("wifi", false);
  for (int i = 0; i < NET_SLOTS; i++) {
    char s[3] = {'s', char('0' + i), 0}, p[3] = {'p', char('0' + i), 0};
    if (i < n) {
      wifiPrefs.putString(s, ssids[i]);
      wifiPrefs.putString(p, passes[i]);
    } else {
      wifiPrefs.remove(s);
      wifiPrefs.remove(p);
    }
  }
  wifiPrefs.end();
}

// Read the list, leaving out one name (or none, for skip = nullptr). Returns how many.
int readSaved(char ssids[][33], char passes[][65], const char *skip) {
  int n = 0;
  for (int i = 0; i < NET_SLOTS; i++)
    if (savedWifi(i, ssids[n], passes[n]) && !(skip && !strcmp(ssids[n], skip))) n++;
  return n;
}

// Save a network as the newest; the same name saved before is replaced, the oldest drops off.
void saveWifi(const char *ssid, const char *pass) {
  char ssids[NET_SLOTS + 1][33], passes[NET_SLOTS + 1][65];
  int n = readSaved(ssids + 1, passes + 1, ssid);
  strlcpy(ssids[0], ssid, 33);
  strlcpy(passes[0], pass, 65);
  writeSaved(ssids, passes, min(n + 1, NET_SLOTS));
}

void forgetWifi(const char *ssid) {
  char ssids[NET_SLOTS][33], passes[NET_SLOTS][65];
  writeSaved(ssids, passes, readSaved(ssids, passes, ssid));
}

// Is this network in the scan? If the scan failed or found nothing, say yes and just try it.
bool wifiNearby(const char *ssid, int found) {
  if (found <= 0) return true;
  for (int i = 0; i < found; i++)
    if (WiFi.SSID(i) == ssid) return true;
  return false;
}

bool joinWifi(const char *ssid, const char *pass) {
  WiFi.begin(ssid, pass);
  Serial.printf("Joining %s", ssid);
  for (uint32_t t = millis(); millis() - t < JOIN_MS && WiFi.status() != WL_CONNECTED;) {
    delay(500);
    Serial.print(".");
  }
  Serial.println();
  if (WiFi.status() == WL_CONNECTED) return true;
  WiFi.disconnect();
  return false;
}

void startWifi() {
  WiFi.persistent(false);  // the list above is the only copy of the passwords
  WiFi.setHostname(HOSTNAME);
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);  // power saving adds big latency spikes
  int found = WiFi.scanNetworks(false, false, false, SCAN_CHANNEL_MS);
  Serial.printf("WiFi scan: %d networks nearby\n", found);
  char ssid[33], pass[65];
  bool builtInSaved = false;  // the secrets.h network is also in the list: its saved password is newer
  bool joined = false;
  for (int i = 0; i <= NET_SLOTS && !joined; i++) {
    if (i < NET_SLOTS) {
      if (!savedWifi(i, ssid, pass)) continue;
      if (!strcmp(ssid, WIFI_SSID)) builtInSaved = true;
    } else {
      if (!strlen(WIFI_SSID) || builtInSaved) break;
      strlcpy(ssid, WIFI_SSID, sizeof(ssid));
      strlcpy(pass, WIFI_PASSWORD, sizeof(pass));
    }
    if (!wifiNearby(ssid, found)) {
      Serial.printf("%s not in range\n", ssid);
      continue;
    }
    joined = joinWifi(ssid, pass);
  }
  memset(pass, 0, sizeof(pass));
  WiFi.scanDelete();  // free the scan list
  if (joined) {
    Serial.printf("Connected. IP %s\n", WiFi.localIP().toString().c_str());
    return;
  }
  Serial.println("No known network, starting own network instead.");
  WiFi.setAutoReconnect(false);  // stop the station half retrying in the background: it would hop channels
  WiFi.disconnect(false, true);
  WiFi.mode(WIFI_AP_STA);  // the station half only scans, for the setup page
  WiFi.softAP(AP_SSID, AP_PASSWORD);
  WiFi.setSleep(false);
  Serial.printf("Own network \"%s\" up. IP %s\n", AP_SSID, WiFi.softAPIP().toString().c_str());
}

// ---- Setup page: only while the board runs its own network ----

struct NearbyNet {
  char ssid[33];
  int8_t rssi;
  bool open;
};

WebServer *portal = nullptr;     // made only in own-network mode, so it costs nothing at home
NearbyNet *nearby = nullptr;
uint8_t nearbyCount = 0;
bool scanning = false;
char portalCode[17];             // goes in every form; a change without it is refused
uint32_t lastChange = 0, restartAt = 0;
bool restartSoon = false;        // a network was saved: restart once the reply has gone

void startScan() {
  if (scanning) return;
  scanning = WiFi.scanNetworks(true, false, false, SCAN_CHANNEL_MS) == WIFI_SCAN_RUNNING;
}

// Copy the scan into our short list (strongest first, one line per name) and free the core's.
void takeScan(int found) {
  nearbyCount = 0;
  for (int i = 0; i < found && nearbyCount < NEARBY_MAX; i++) {
    String s = WiFi.SSID(i);
    if (!s.length()) continue;  // hidden network
    bool dup = false;
    for (int k = 0; k < nearbyCount && !dup; k++) dup = s == nearby[k].ssid;
    if (dup) continue;
    NearbyNet &n = nearby[nearbyCount++];
    strlcpy(n.ssid, s.c_str(), sizeof(n.ssid));
    n.rssi = WiFi.RSSI(i);
    n.open = WiFi.encryptionType(i) == WIFI_AUTH_OPEN;
  }
  WiFi.scanDelete();
}

void pagePut(const char *s) { portal->sendContent(s, strlen(s)); }

// Network names come from anyone nearby: escape them before they go into the page.
void pagePutEscaped(const char *s) {
  char buf[33 * 6 + 1];
  size_t n = 0;
  for (; *s && n < sizeof(buf) - 7; s++) {
    const char *e = nullptr;
    switch (*s) {
      case '&': e = "&amp;"; break;
      case '<': e = "&lt;"; break;
      case '>': e = "&gt;"; break;
      case '"': e = "&quot;"; break;
      case '\'': e = "&#39;"; break;
    }
    if (e) n += strlcpy(buf + n, e, sizeof(buf) - n);
    else buf[n++] = *s;
  }
  buf[n] = 0;
  pagePut(buf);
}

void pagePutCode() {
  pagePut("<input type=hidden name=c value=");
  pagePut(portalCode);
  pagePut(">");
}

const char PAGE_TOP[] =
    "<!doctype html><html><head><meta charset=utf-8>"
    "<meta name=viewport content='width=device-width,initial-scale=1'><title>BoardCam WiFi</title>"
    "<style>body{font:16px sans-serif;max-width:30em;margin:1em auto;padding:0 1em}"
    "label{display:block;padding:.4em 0}input[type=text],input[type=password]{width:100%;"
    "box-sizing:border-box;padding:.5em;font-size:16px}button{padding:.5em 1em;font-size:16px;"
    "margin:.4em 0}small{color:#777}form.f{display:flex;justify-content:space-between;align-items:center}"
    "</style></head><body><h2>BoardCam WiFi</h2>";

void startPage() {
  portal->sendHeader("Cache-Control", "no-store");
  portal->setContentLength(CONTENT_LENGTH_UNKNOWN);
  portal->send(200, "text/html", "");
  pagePut(PAGE_TOP);
}

void endPage() {
  pagePut("</body></html>");
  portal->sendContent("", 0);  // end of the chunked reply
}

// A short page with one message, e.g. "saved, restarting".
void sayPage(int code, const char *msg, const char *name, bool back) {
  portal->sendHeader("Cache-Control", "no-store");
  portal->setContentLength(CONTENT_LENGTH_UNKNOWN);
  portal->send(code, "text/html", "");
  pagePut(PAGE_TOP);
  pagePut("<p>");
  pagePut(msg);
  if (name) {
    pagePut(" <b>");
    pagePutEscaped(name);
    pagePut("</b>");
  }
  pagePut("</p>");
  if (back) pagePut("<p><a href=/>Back</a></p>");
  endPage();
}

void pageMain() {
  char line[48];
  startPage();
  pagePut("<form method=post action=/save>");
  pagePutCode();
  if (scanning) pagePut("<meta http-equiv=refresh content=2><p><i>Looking for networks...</i></p>");
  else if (!nearbyCount) pagePut("<p>No networks found.</p>");
  else pagePut("<p>Pick your network:</p>");
  for (int i = 0; i < nearbyCount; i++) {
    pagePut("<label><input type=radio name=pick value=\"");
    pagePutEscaped(nearby[i].ssid);
    pagePut("\"> ");
    pagePutEscaped(nearby[i].ssid);
    snprintf(line, sizeof(line), " <small>%d dBm%s</small></label>", nearby[i].rssi, nearby[i].open ? ", open" : "");
    pagePut(line);
  }
  pagePut("<label>Or type its name<input type=text name=ssid maxlength=32 autocapitalize=none autocorrect=off "
      "spellcheck=false></label><label>Password<input type=password name=pass maxlength=64></label>"
      "<button>Save and restart</button></form><form method=post action=/scan>");
  pagePutCode();
  pagePut("<button>Scan again</button></form><h3>Saved networks</h3>");
  char ssid[33], pass[65];
  int saved = 0;
  for (int i = 0; i < NET_SLOTS; i++) {
    if (!savedWifi(i, ssid, pass)) continue;
    saved++;
    pagePut("<form class=f method=post action=/forget>");
    pagePutCode();
    pagePut("<input type=hidden name=s value=\"");
    pagePutEscaped(ssid);
    pagePut("\"><span>");
    pagePutEscaped(ssid);
    pagePut("</span><button>Forget</button></form>");
  }
  memset(pass, 0, sizeof(pass));
  if (!saved) pagePut("<p>None yet.</p>");
  if (strlen(WIFI_SSID)) {
    pagePut("<p>Built into the firmware: ");
    pagePutEscaped(WIFI_SSID);
    pagePut("</p>");
  }
  pagePut("<p><small>At boot the board tries these in order (it keeps the newest 3). If none is in range it "
      "starts this network again.</small></p>");
  endPage();
}

// Every change must name the board itself, carry this boot's code, and not come too fast.
bool changeAllowed() {
  uint32_t now = millis();
  if (lastChange && now - lastChange < CHANGE_GAP_MS) {
    sayPage(429, "Too fast: wait a moment and try again.", nullptr, true);
    return false;
  }
  lastChange = now;
  String host = portal->hostHeader();
  bool hostOk = host == WiFi.softAPIP().toString() || host.equalsIgnoreCase(HOSTNAME ".local");
  if (!hostOk || portal->arg("c") != portalCode) {
    sayPage(403, "Refused: open the setup page again and retry.", nullptr, true);
    return false;
  }
  return true;
}

void seeMain() {  // after a change, send the browser back to the page (a reload won't repeat it)
  portal->sendHeader("Location", "/");
  portal->send(303);
}

void pageSave() {
  if (!changeAllowed()) return;
  String ssid = portal->arg("ssid");
  if (!ssid.length()) ssid = portal->arg("pick");
  String pass = portal->arg("pass");
  if (!ssid.length() || ssid.length() > 32) {
    sayPage(400, "Pick a network, or type its name (up to 32 characters).", nullptr, true);
  } else if (pass.length() && (pass.length() < 8 || pass.length() > 64)) {
    sayPage(400, "WiFi passwords are 8 to 63 characters (leave it empty for an open network).", nullptr, true);
  } else {
    saveWifi(ssid.c_str(), pass.c_str());
    Serial.printf("Setup page: saved %s, restarting\n", ssid.c_str());
    sayPage(200, "Saved. Restarting now to join", ssid.c_str(), false);
    restartAt = millis();
    restartSoon = true;
  }
  pass.clear();
}

void pageForget() {
  if (!changeAllowed()) return;
  String ssid = portal->arg("s");
  forgetWifi(ssid.c_str());
  Serial.printf("Setup page: forgot %s\n", ssid.c_str());
  seeMain();
}

void pageScan() {
  if (!changeAllowed()) return;
  startScan();
  seeMain();
}

void setupPortalBegin() {
  if (portal || !(WiFi.getMode() & WIFI_MODE_AP)) return;
  if (strlen(AP_PASSWORD) < 8) {
    Serial.println("No setup page: AP_PASSWORD needs 8 or more characters");
    return;
  }
  snprintf(portalCode, sizeof(portalCode), "%08lx%08lx", (unsigned long)esp_random(), (unsigned long)esp_random());
  nearby = new NearbyNet[NEARBY_MAX];
  portal = new WebServer(80);
  portal->enableDelay(false);  // never pause loop(): the camera bridge shares it
  portal->on("/", HTTP_GET, pageMain);
  portal->on("/save", HTTP_POST, pageSave);
  portal->on("/forget", HTTP_POST, pageForget);
  portal->on("/scan", HTTP_POST, pageScan);
  portal->onNotFound(seeMain);
  portal->begin();
  startScan();
  Serial.printf("Setup page: join \"%s\", then open http://%s\n", AP_SSID, WiFi.softAPIP().toString().c_str());
}

void setupPortalLoop() {
  if (!portal) return;
  portal->handleClient();
  if (scanning) {
    int found = WiFi.scanComplete();
    if (found >= 0) takeScan(found);
    if (found != WIFI_SCAN_RUNNING) scanning = false;
  }
  if (restartSoon && millis() - restartAt > RESTART_MS) ESP.restart();
}

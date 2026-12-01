/*
  Test sketch for wifi_setup.ino (wifi_setup.ino here is a link to ../wifi_setup.ino).

  The built-in network below is a placeholder that doesn't exist, so with nothing saved the board
  starts its own network "BoardCam-test" and the setup page. Join it (password below) and open
  http://192.168.4.1 to save a network; after the restart it should join that one.

  USB serial (115200) commands: l = list saved networks, c = forget them all, r = restart.
*/

#include <WiFi.h>

// Placeholders only: never put real secrets in this file.
#define WIFI_SSID "example-not-a-network"
#define WIFI_PASSWORD "example-password"
#define AP_PASSWORD "boardcam-test"  // 8 or more characters, or there's no setup page
#define AP_SSID "BoardCam-test"      // not "BoardCam", so it can't be mixed up with the real camera
#define HOSTNAME "boardcam-test"

void listSaved() {
  char ssid[33], pass[65];
  Serial.println("Saved networks (newest first):");
  for (int i = 0; savedWifi(i, ssid, pass); i++)  // saved slots never have gaps
    Serial.printf("  %d: %s (password %u characters)\n", i, ssid, (unsigned)strlen(pass));
}

void setup() {
  Serial.begin(115200);
  Serial.setTxTimeoutMs(0);
  delay(1500);
  Serial.printf("wifi_setup test. Free memory at start %u bytes\n", (unsigned)ESP.getFreeHeap());
  listSaved();
  startWifi();
  Serial.printf("Free memory after WiFi %u bytes\n", (unsigned)ESP.getFreeHeap());
  setupPortalBegin();
  Serial.printf("Free memory after setup page %u bytes\n", (unsigned)ESP.getFreeHeap());
}

void loop() {
  setupPortalLoop();
  if (Serial.available()) {
    char c = Serial.read();
    if (c == 'l') listSaved();
    if (c == 'c') {
      char ssid[33], pass[65];
      while (savedWifi(0, ssid, pass)) forgetWifi(ssid);
      Serial.println("Forgot all saved networks");
    }
    if (c == 'r') ESP.restart();
  }
  static uint32_t lastReport = 0;
  if (millis() - lastReport > 10000) {
    lastReport = millis();
    Serial.printf("mode %d, joined %d, clients on own network %d, free memory %u (lowest %u)\n", WiFi.getMode(),
                  WiFi.status() == WL_CONNECTED, WiFi.softAPgetStationNum(), (unsigned)ESP.getFreeHeap(), (unsigned)ESP.getMinFreeHeap());
  }
  delay(1);
}

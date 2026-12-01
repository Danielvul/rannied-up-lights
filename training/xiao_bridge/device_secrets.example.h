// The camera's settings for the cloud VM. Don't fill this in by hand: run
//     cloud/setup/new_device_key.sh boardcam
// which writes device_secrets.h (gitignored, never commit it) with a fresh random key and VM_HOST from
// cloud/setup/site.env, and prints the key's SHA-256 to add in the portal (Cameras -> Add a camera).
// Without device_secrets.h the bridge still builds, and the camera always plays (no training).
#pragma once
#define DEVICE_NAME "boardcam"   // lower case letters, digits and -, as added in the portal
#define DEVICE_KEY "0000000000000000000000000000000000000000000000000000000000000000"  // 64 hex characters
#define VM_HOST "cam.example.com"  // your VM's name (OPENCORN_HOSTNAME in site.env)

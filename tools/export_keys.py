"""Export your Find Hub tags' identity keys for findmy_station.

Copy this file into your GoogleFindMyTools folder (next to main.py) and run it
there with the same Python you use for GoogleFindMyTools:

    python export_keys.py

It signs in the same way main.py does (Auth/secrets.json), lists your trackers,
decrypts each tracker's identity key with your account's owner key, and writes
findmy-keys.json (readable only by you).  It prints tag names, never keys.

Then, on the station:

    python -m findmy_station import-keys findmy-keys.json

The keys are secrets: anyone who has one can follow that tag.  Delete
findmy-keys.json once it's imported.
"""

import json
import os
import sys

try:
    from NovaApi.ListDevices.nbe_list_devices import request_device_list
    from ProtoDecoders.decoder import parse_device_list_protobuf
    from NovaApi.ExecuteAction.LocateTracker.decrypt_locations import retrieve_identity_key
except ImportError as e:
    sys.exit(f"Run this from inside the GoogleFindMyTools folder, with its Python environment ({e}).")

OUT = "findmy-keys.json"


def main():
    print("Loading your trackers...")
    devices = parse_device_list_protobuf(request_device_list())
    tags, seen = [], {}
    for device in devices.deviceMetadata:
        reg = device.information.deviceRegistration
        if not reg.encryptedUserSecrets.encryptedIdentityKey:
            continue
        name = device.userDefinedDeviceName or "Tag"
        seen[name] = seen.get(name, 0) + 1
        if seen[name] > 1:
            name = f"{name} {seen[name]}"
        eik = retrieve_identity_key(reg)
        if len(eik) != 32:
            print(f"Skipped {name}: its key is {len(eik)} bytes, not 32.")
            continue
        tags.append({"name": name, "eik": eik.hex(), "paired": int(reg.pairDate) or None})

    if not tags:
        sys.exit("No trackers with an identity key were found on this account.")
    fd = os.open(OUT, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"format": "findmy-station-keys/1", "tags": tags}, f, indent=2)
    print(f"Wrote {len(tags)} tag(s) to {os.path.abspath(OUT)}: " + ", ".join(t["name"] for t in tags))
    print("Copy it to the station, run import-keys, then delete it.")


if __name__ == "__main__":
    main()

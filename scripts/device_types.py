import json
from pathlib import Path

ds = json.loads((Path(r"D:\lightd\data\devices.json")).read_text(encoding="utf-8"))
offline = {
    "Couch light", "Bathroom light 1", "Bathroom light 2",
    "Bathroom light 3", "Bathroom light 4", "Kitchen light 1",
}
for d in ds:
    mark = "OFFLINE" if d["deviceName"] in offline else ""
    print(f"{d['deviceName']:<24} {d['sku']:<7} {d.get('type', '?'):<34} {mark}")

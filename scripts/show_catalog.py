import json
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "data"
scenes = json.loads((DATA / "scenes.json").read_text(encoding="utf-8"))
diy = json.loads((DATA / "diy_scenes.json").read_text(encoding="utf-8"))

print("encoding check (PowerShell rendered these as 'GreenA-hat Reign'):")
for s in scenes["Bedroom Lamp"]["scenes"][:8]:
    print("   ", repr(s["name"]))

print("\nYOUR OWN DIY SCENES:")
for dev, info in diy.items():
    print(f"  {dev:<24} " + ", ".join(x["name"] for x in info["scenes"]))

print("\nsample of the 240 scenes on Living Room TV Backlight:")
names = [x["name"] for x in scenes["Living Room TV Backlig"]["scenes"][:18]]
print("   " + " | ".join(names))

print("\nscene payload shape (what a theme compiles to):")
print("   ", json.dumps(scenes["Bedroom Lamp"]["scenes"][0], ensure_ascii=False))

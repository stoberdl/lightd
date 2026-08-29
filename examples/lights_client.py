"""Minimal lightd client for the VM, with the Discord identity check that the
API itself cannot perform.

The API only ever sees the bot's token. If the bot forwards every message it
reads, then everyone in that channel effectively holds that token - so the
allowlist below is the control that actually keeps other people out.
"""

import os

import httpx

BASE = os.environ.get("LIGHTD_URL", "http://192.168.1.86:8787")
TOKEN = os.environ["LIGHTD_TOKEN"]          # never hard-code this

# Your numeric Discord snowflake. Not a username - those can be changed.
OWNER_ID = int(os.environ.get("DISCORD_OWNER_ID", "0"))


class Lights:
    def __init__(self, actor: str):
        self._c = httpx.Client(
            base_url=BASE,
            headers={"Authorization": f"Bearer {TOKEN}", "X-Actor": actor},
            timeout=45,
        )

    def manifest(self):
        return self._c.get("/manifest").raise_for_status().json()

    def find_scenes(self, query: str):
        r = self._c.get("/scenes/search", params={"q": query})
        return r.raise_for_status().json()["results"]

    def state(self, device: str):
        return self._c.get(f"/devices/{device}/state").raise_for_status().json()

    def command(self, device: str, action: str, value=None):
        r = self._c.post(f"/devices/{device}/command",
                         json={"action": action, "value": value})
        r.raise_for_status()
        return r.json()

    def apply_theme(self, name: str):
        return self._c.post(f"/themes/{name}/apply").raise_for_status().json()


def authorised(message) -> bool:
    """Every gate that must pass before a Discord message touches the lights."""
    if message.author.bot:
        return False                       # no bots, no webhooks
    if message.author.id != OWNER_ID:
        return False                       # the allowlist of one
    return True


# --- example discord.py wiring -------------------------------------------
#
# @client.event
# async def on_message(message):
#     if not authorised(message):
#         return                           # silently ignore, before any API call
#     lights = Lights(actor=f"discord:{message.author.id}")
#     if message.content.startswith("!fall"):
#         result = lights.apply_theme("fall")
#         await message.channel.send(
#             f"applied to {len(result['applied'])} devices"
#         )

if __name__ == "__main__":
    lights = Lights(actor="cli:test")
    m = lights.manifest()
    print(f"{m['counts']['controllable']} controllable devices, "
          f"{m['counts']['scenes']} scenes")
    for d in m["devices"]:
        if not d["virtual"]:
            print(f"  {d['name']:<24} {d['sku']:<7} "
                  f"{'+'.join(d['transports']):<12} {d['scene_count']:>4} scenes")

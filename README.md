# lightd

One local API for every light in the house. It talks to Govee lights over their cloud, the local network and Bluetooth, and to Home Assistant, and picks whichever works. I build it with Claude.

- **Themes:** "candlelight" or "ocean" becomes the best matching scene each light actually has (`themes/`).
- **Automations:** time, sunset, weather and conditions written as small expressions (`lightd/expr.py`).
- **Checks its work:** it reads the lights back instead of trusting the cloud's "ok" (`lightd/dreamble.py`, `lightd/cloudstate.py`).
- **Quiet and careful:** night dimming, manual changes are respected, and new automations need approval.

My dashboard for it is [lights-and-automation](https://github.com/stoberdl/lights-and-automation). The API is described in [CLIENT.md](CLIENT.md).

Addresses, device IDs and the location here are placeholders. Set your own, along with your Govee key, before running it. The history was rebuilt from dated saved versions, from before this project used git.

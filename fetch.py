import asyncio
import json
import os
import sys
from pathlib import Path
from dtek_client import DtekClient

CITY = os.environ["DTEK_CITY"]
STREET = os.environ["DTEK_STREET"]
HOUSE = os.environ["DTEK_HOUSE"]

OUT = Path("data/outage.json")
HIST = Path("data/history.jsonl")

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


async def main() -> None:
    async with DtekClient(
        "oem",
        user_agent=BROWSER_UA,
        discover_ajax_url=True,
    ) as client:
        response = await client.get_home_num(CITY, STREET)

    entry = response.houses.get(HOUSE)
    if entry is None:
        sys.exit("house not found")

    dump = response.model_dump()
    e = entry.model_dump()
    state = {
        "site_updated": dump.get("update_timestamp"),
        "groups": sorted(e.get("group_ids") or []),
        "outage": {
            k: e.get(k)
            for k in ("sub_type", "start_date", "end_date", "outage_type", "voluntarily")
        },
        "show_cur_outage_param": dump.get("show_cur_outage_param"),
    }

    new_text = json.dumps(state, ensure_ascii=False, indent=2, default=str)
    old_text = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
    if new_text == old_text:
        print("[info] no changes in outage state")
        return

    OUT.parent.mkdir(exist_ok=True)
    old_outage = json.loads(old_text).get("outage") if old_text else None
    if old_outage != state["outage"]:
        with HIST.open("a", encoding="utf-8") as f:
            f.write(json.dumps(state, ensure_ascii=False, default=str) + "\n")

    OUT.write_text(new_text, encoding="utf-8")
    print("[info] updated data/outage.json")


if __name__ == "__main__":
    asyncio.run(main())

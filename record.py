"""录破冰船和被带货船的船位。每运行一次，就查一遍最新位置，追加到表里。

数据来自芬兰 Fintraffic 的免费接口（digitraffic.fi，许可 CC BY 4.0），不用注册。
接口只给每条船的最新位置，过去的查不到，所以要定时来录。

用法：
  python3 record.py 存数据的文件夹
  python3 record.py 存数据的文件夹 --minutes-since-last   只看上一次录到是几分钟以前
"""

import csv
import gzip
import http.client
import json
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

API = "https://meri.digitraffic.fi/api"
TIME = "%Y-%m-%dT%H:%M:%SZ"  # 时间全用 UTC，比北京时间早 8 小时
COLUMNS = ["recorded_at", "name", "mmsi", "position_at", "lat", "lon",
           "speed_kn", "course", "heading", "nav_status"]


def fetch(path):
    """查一次接口。不通就等一会儿再试，一共试 4 次。"""
    request = urllib.request.Request(API + path, headers={
        "Accept-Encoding": "gzip",                       # 接口要求压缩传输
        "Digitraffic-User": "icebreaker-positions/1.0",  # 接口希望写明是谁在查
    })
    for wait in (5, 15, 40, None):
        try:
            with urllib.request.urlopen(request, timeout=30) as reply:
                body = reply.read()
                if reply.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                return json.loads(body)
        except (OSError, ValueError, http.client.HTTPException) as error:
            if wait is None:
                raise
            print(f"没查成（{error}），{wait} 秒后再试")
            time.sleep(wait)


def fetch_escorts():
    """最近一周的护航记录：谁带谁、计划几点带。查不到就返回空的，不耽误录破冰船。"""
    try:
        return fetch("/winter-navigation/v2/vessels")["vessels"]
    except Exception as error:
        print("护航记录没查成，这一趟只录破冰船：", error)
        return []


def load_icebreakers(folder, escorts):
    """读破冰船名单。护航记录里有新的破冰船，就加进名单。"""
    file = folder / "icebreakers.csv"
    with file.open(encoding="utf-8", newline="") as f:
        ships = {int(row["mmsi"]): row["name"] for row in csv.DictReader(f)}

    for vessel in escorts:
        for job in (vessel.get("activities") or []) + (vessel.get("plannedAssistances") or []):
            helper = job.get("assistingVessel") or {}
            mmsi, name = helper.get("mmsi"), helper.get("name")
            if mmsi and mmsi not in ships:
                ships[mmsi] = name
                with file.open("a", encoding="utf-8", newline="") as f:
                    csv.writer(f, lineterminator="\n").writerow([mmsi, name, helper.get("imo")])
                print("名单里加了一条新破冰船：", name, mmsi)
    return ships


def find_cargo_ships(escorts, now):
    """护航记录里被带的船。返回两样：船号对船名，船号对计划。

    计划写成一串，例如 "2026-12-24T00:18:00Z/2026-12-24T01:45:00Z ZEUS OF FINLAND 0"，
    意思是计划几点到几点、由谁带、排第几（0 是第一个）。几个计划用 " | " 隔开。
    """
    names, plans = {}, {}
    for vessel in escorts:
        planned = [p for p in vessel.get("plannedAssistances") or [] if p.get("assistingVessel")]
        done = [a for a in vessel.get("activities") or [] if a.get("assistingVessel")]
        if not vessel.get("mmsi") or not (planned or done):  # 没船号的，或者自己就是破冰船
            continue
        names[vessel["mmsi"]] = vessel["name"]
        texts = []
        for plan in sorted(planned, key=lambda p: p["startTime"]):
            start, end = (datetime.fromisoformat(plan[k].replace("Z", "+00:00")).astimezone(timezone.utc)
                          for k in ("startTime", "endTime"))
            if now - end < timedelta(hours=24):  # 过期一天以上的计划不要
                texts.append(f"{start:{TIME}}/{end:{TIME}} {plan['assistingVessel']['name']} {plan['queuePosition']}")
        plans[vessel["mmsi"]] = " | ".join(texts)
    return names, plans


def save(file, names, latest, now, plans=None):
    """把这些船的位置追加到表里。位置和计划都没变的船，不重复记。"""
    file.parent.mkdir(parents=True, exist_ok=True)
    first_time = not file.exists()
    last = {}
    if not first_time:
        with file.open(encoding="utf-8", newline="") as f:
            last = {row["mmsi"]: row for row in csv.DictReader(f)}  # 每条船最后一次的记录

    added = 0
    with file.open("a", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        if first_time:
            writer.writerow(COLUMNS + (["plans"] if plans is not None else []))
        for mmsi, name in names.items():
            before = last.get(str(mmsi), {})
            position = [""] * 7  # 没信号的船，位置空着
            if mmsi in latest:
                lon, lat = latest[mmsi]["geometry"]["coordinates"][:2]  # 接口先给经度，后给纬度
                info = latest[mmsi]["properties"]
                sent = datetime.fromtimestamp(info["timestampExternal"] / 1000, timezone.utc)
                position = [sent.strftime(TIME), lat, lon,
                            info.get("sog"), info.get("cog"), info.get("heading"), info.get("navStat")]
            moved = position[0] != "" and position[0] != before.get("position_at")
            replanned = plans is not None and plans[mmsi] != before.get("plans", "")
            if moved or replanned:
                writer.writerow([now.strftime(TIME), name, mmsi, *position]
                                + ([plans[mmsi]] if plans is not None else []))
                added += 1
    return added


def record(folder, now):
    """查一遍，写两张表：data 里是破冰船，一天一张；cargo 里是被带的货船，船多，一小时一张。"""
    latest = {ship["mmsi"]: ship for ship in fetch("/ais/v1/locations")["features"]}
    escorts = fetch_escorts()

    icebreakers = load_icebreakers(folder, escorts)
    found = [mmsi for mmsi in icebreakers if mmsi in latest]
    if not found:
        raise ValueError("一条破冰船都没查到，接口可能改版了")
    added = save(folder / "data" / f"{now:%Y-%m-%d}.csv", icebreakers, latest, now)
    print(f"破冰船：名单 {len(icebreakers)} 条，24 小时内有信号的 {len(found)} 条，新增 {added} 行")

    names, plans = find_cargo_ships(escorts, now)
    names = {mmsi: name for mmsi, name in names.items() if mmsi not in icebreakers}
    if names:
        added = save(folder / "cargo" / f"{now:%Y-%m-%d}" / f"{now:%H}.csv", names, latest, now, plans)
        print(f"货船：最近一周被带过或有计划的 {len(names)} 条，有信号的 {len(set(names) & set(latest))} 条，新增 {added} 行")


def minutes_since_last_record(folder, now):
    """上一次录到，是几分钟以前。"""
    last = ""
    for file in sorted((folder / "data").glob("*.csv"))[-2:]:
        with file.open(encoding="utf-8", newline="") as f:
            last = max([last, *(row["recorded_at"] for row in csv.DictReader(f))])
    if not last:
        return 10**6
    last = datetime.strptime(last, TIME).replace(tzinfo=timezone.utc)
    return int((now - last).total_seconds() // 60)


def main(folder, now):
    try:
        record(folder, now)
    except Exception as error:  # 接口偶尔不通，或者拒绝，很正常。报个错，接力过两分钟会再来一趟
        print("这一趟没录到：", error)
        sys.exit(1)


if __name__ == "__main__":
    folder, now = Path(sys.argv[1]), datetime.now(timezone.utc)
    if "--minutes-since-last" in sys.argv:
        print(minutes_since_last_record(folder, now))
    else:
        main(folder, now)

import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

API_URL = "https://api.render.com/v1/services"
DATA_FILE = Path("data.json")
KEEP_DAYS = 30


def fetch_services(api_key):
    services = []
    cursor = None
    seen_cursors = set()

    while True:
        params = {"limit": 100}
        if cursor:
            params["cursor"] = cursor

        url = API_URL + "?" + urllib.parse.urlencode(params)
        request = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
            },
        )

        with urllib.request.urlopen(request, timeout=30) as response:
            items = json.load(response)

        if not isinstance(items, list):
            raise ValueError("サービス一覧が想定外の形式です")

        for item in items:
            service = item.get("service", {})
            services.append({
                "id": service.get("id"),
                "name": service.get("name"),
                "type": service.get("type"),
                # suspended はスリープ状態とは別の情報です。
                "suspended": service.get("suspended"),
            })

        if len(items) < 100:
            break

        next_cursor = items[-1].get("cursor")
        if not next_cursor:
            break
        if next_cursor in seen_cursors:
            raise ValueError("ページネーションのカーソルが重複しました")

        seen_cursors.add(next_cursor)
        cursor = next_cursor

    return sorted(services, key=lambda service: service.get("name") or "")


def main():
    api_key = os.environ.get("RENDER_API_KEY")
    if not api_key:
        raise RuntimeError("RENDER_API_KEY が設定されていません")

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=KEEP_DAYS)

    if DATA_FILE.exists():
        data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    else:
        data = {"snapshots": []}

    # 取得に失敗した場合は既存データを上書きしません。
    services = fetch_services(api_key)

    snapshots = []
    for snapshot in data.get("snapshots", []):
        try:
            timestamp = datetime.fromisoformat(
                snapshot["timestamp"].replace("Z", "+00:00")
            )
            if timestamp >= cutoff:
                snapshots.append(snapshot)
        except (KeyError, TypeError, ValueError):
            continue

    snapshots.append({
        "timestamp": now.isoformat(),
        "services": services,
    })

    DATA_FILE.write_text(
        json.dumps(
            {"snapshots": snapshots},
            ensure_ascii=False,
            indent=2,
        ) + "\n",
        encoding="utf-8",
    )

    print(f"{len(services)} 件のサービスを記録しました")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"収集に失敗しました: {error}", file=sys.stderr)
        sys.exit(1)
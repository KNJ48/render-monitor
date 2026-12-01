import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

API_BASE = "https://api.render.com/v1"
DATA_FILE = Path("data.json")

# 日本時間
JST = timezone(timedelta(hours=9))

# 通信量の取得粒度：1時間
RESOLUTION_SECONDS = 3600


def iso_utc(dt):
    """日時をUTCのISO 8601形式にする"""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def api_get(path, params, api_key):
    query = urllib.parse.urlencode(params, doseq=True)
    url = API_BASE + path

    if query:
        url += "?" + query

    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        },
    )

    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.load(response)

    except urllib.error.HTTPError as error:
        # APIキーやレスポンス本文はログに表示しない
        raise RuntimeError(f"Render API HTTP {error.code}") from error

    except urllib.error.URLError as error:
        raise RuntimeError("Render APIへの接続に失敗しました") from error


def fetch_services(api_key):
    """Renderのサービス一覧を取得する"""
    services = []
    cursor = None
    seen_cursors = set()

    while True:
        params = {"limit": 100}

        if cursor:
            params["cursor"] = cursor

        items = api_get("/services", params, api_key)

        if not isinstance(items, list):
            raise ValueError("サービス一覧が想定外の形式です")

        for item in items:
            service = item.get("service", {})

            if not service.get("id"):
                continue

            services.append({
                "id": service["id"],
                "name": service.get("name") or "名前なし",
                "type": service.get("type") or "不明",
                "suspended": service.get("suspended"),
            })

        if len(items) < 100:
            break

        next_cursor = items[-1].get("cursor")

        if not next_cursor:
            raise ValueError("次ページのカーソルがありません")

        if next_cursor in seen_cursors:
            raise ValueError("ページネーションのカーソルが重複しました")

        seen_cursors.add(next_cursor)
        cursor = next_cursor

    return sorted(
        services,
        key=lambda service: service["name"].lower()
    )


def fetch_bandwidth(service_id, start, end, api_key):
    """指定したサービスの通信量を取得する"""
    result = api_get(
        "/metrics/bandwidth",
        {
            "resource": service_id,
            "startTime": iso_utc(start),
            "endTime": iso_utc(end),
            "resolutionSeconds": RESOLUTION_SECONDS,
        },
        api_key,
    )

    if not isinstance(result, list):
        raise ValueError("通信量データが想定外の形式です")

    series = []

    for entry in result:
        if not isinstance(entry, dict):
            raise ValueError("通信量の系列が想定外の形式です")

        values = entry.get("values")

        if not isinstance(values, list):
            raise ValueError("通信量のvaluesが想定外の形式です")

        points = []

        for point in values:
            if not isinstance(point, dict):
                raise ValueError("通信量のデータ点が想定外の形式です")

            timestamp = point.get("timestamp")
            value = point.get("value")

            if (
                not isinstance(timestamp, str)
                or isinstance(value, bool)
                or not isinstance(value, (int, float))
            ):
                raise ValueError(
                    "通信量の時刻または値が想定外の形式です"
                )

            points.append({
                "timestamp": timestamp,
                "value": value,
            })

        series.append({
            "unit": entry.get("unit"),
            "labels": entry.get("labels", []),
            "values": points,
        })

    return series


def main():
    api_key = os.environ.get("RENDER_API_KEY")

    if not api_key:
        raise RuntimeError("RENDER_API_KEY が設定されていません")

    # 取得終了時刻
    end = datetime.now(timezone.utc)

    # 日本時間の「今月1日 00:00:00」
    now_jst = end.astimezone(JST)
    start = now_jst.replace(
        day=1,
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    )

    print(f"取得開始: {iso_utc(start)}")
    print(f"取得終了: {iso_utc(end)}")

    # サービス一覧の取得に失敗した場合は、既存データを上書きしない
    services = fetch_services(api_key)

    results = []

    for service in services:
        print(f"通信量を取得中: {service['name']}")

        try:
            bandwidth = fetch_bandwidth(
                service["id"],
                start,
                end,
                api_key,
            )

            result = {
                **service,
                "bandwidth_status": "ok",
                "bandwidth": bandwidth,
            }

        except Exception as error:
            # 1サービスの失敗で全体を止めない
            print(
                f"通信量の取得に失敗: {service['name']} "
                f"({type(error).__name__}: {error})",
                file=sys.stderr,
            )

            result = {
                **service,
                "bandwidth_status": "error",
                "bandwidth": [],
            }

        results.append(result)

    data = {
        "generated_at": iso_utc(end),
        "period_start": iso_utc(start),
        "period_end": iso_utc(end),
        "period_timezone": "Asia/Tokyo",
        "resolution_seconds": RESOLUTION_SECONDS,
        "services": results,
    }

    # 一時ファイルを経由して保存
    temporary_file = DATA_FILE.with_suffix(".json.tmp")

    temporary_file.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    temporary_file.replace(DATA_FILE)

    errors = sum(
        1
        for service in results
        if service["bandwidth_status"] == "error"
    )

    print(f"{len(results)} 件を処理しました")
    print(f"通信量の取得エラー: {errors} 件")


if __name__ == "__main__":
    try:
        main()

    except Exception as error:
        print(
            f"収集に失敗しました: "
            f"{type(error).__name__}: {error}",
            file=sys.stderr,
        )
        sys.exit(1)
